"""Linux-only real process/CLI smoke test with entirely synthetic local data."""

import json
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

import bcrypt
import pytest

from monitor.collector import Collector
from monitor.config import Config
from monitor.source import Source


pytestmark = pytest.mark.skipif(sys.platform != 'linux', reason='requires an actual Linux kernel')


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def wait_http(url, child):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise AssertionError('monitor exited before HTTP startup')
        try:
            with urllib.request.urlopen(url + '/login', timeout=1) as response:
                if response.status == 200:
                    return
        except (OSError, urllib.error.URLError):
            time.sleep(.1)
    raise AssertionError('monitor HTTP startup timeout')


def test_linux_process_identity_standalone_start_restart_and_duplicate_lock(tmp_path):
    # This fixture only sleeps. It does not load a model, run a workflow or
    # listen as a ComfyUI instance; its identity is checked through real psutil.
    comfy = tmp_path / 'SyntheticComfyUI'
    comfy.mkdir()
    script = comfy / 'main.py'
    script.write_text('import time\ntime.sleep(60)\n')
    fixture = subprocess.Popen([sys.executable, str(script), '--port', '8180'])
    child = None
    try:
        source, users, target = tmp_path / 'scheduler.sqlite3', tmp_path / 'users.json', tmp_path / 'monitor.sqlite3'
        password = secrets.token_urlsafe(24)
        users.write_text(json.dumps({'test-admin': {'username': 'synthetic-admin', 'admin': True,
            'password': bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()}}))
        with sqlite3.connect(source) as db:
            db.executescript('''
                CREATE TABLE scheduler_jobs(sequence INTEGER PRIMARY KEY,prompt_id TEXT UNIQUE,
                    owner_id TEXT,status TEXT,submitted_at REAL,started_at REAL,finished_at REAL,
                    worker_port INTEGER,ingress_port INTEGER,wait_round INTEGER,error TEXT);
                CREATE INDEX scheduler_jobs_status_priority ON scheduler_jobs(status,sequence);
                CREATE TABLE scheduler_workers(port INTEGER PRIMARY KEY,pid INTEGER,
                    active_prompt_id TEXT,last_heartbeat REAL);
            ''')
            now = time.time()
            db.execute('INSERT INTO scheduler_workers VALUES (8180,?,NULL,?)', (fixture.pid, now))
            db.execute('INSERT INTO scheduler_jobs VALUES (1,?,?,?,?,?,?,?,?,?,?)',
                       ('linux-synthetic-job','test-admin','completed',now-20,now-19,now-1,8180,8180,0,None))
        before = source.read_bytes()
        config = Config(source, users, target, disk_paths=[tmp_path]).validate()
        collector = Collector(Source(source), config)
        row = collector.sample()['instances'][0]
        assert row['connection'] == 'online' and row['identity_verified']
        assert row['rss_bytes'] > 0 and row['cpu_percent'] is None
        time.sleep(.05)
        assert collector.sample()['instances'][0]['cpu_percent'] is not None
        port = free_port()
        command = [sys.executable, '-m', 'monitor', '--scheduler', str(source), '--users', str(users),
                   '--database', str(target), '--host', '127.0.0.1', '--port', str(port), '--interval', '1']
        origin = 'http://127.0.0.1:' + str(port)
        from monitor.security import Store
        import pyotp
        store=Store(users)
        store.provision()
        with store.db(True) as db:invite=store.invite(db,'test-admin')
        for restart in range(2):
            child = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            wait_http(origin, child)
            duplicate = subprocess.run(command[:-4] + ['--port', str(free_port()), '--interval', '1'],
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
            assert duplicate.returncode == 1
            jar = CookieJar()
            client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
            request = urllib.request.Request(origin + '/api/login',
                data=json.dumps({'username': 'synthetic-admin', 'password': password}).encode(),
                headers={'Content-Type': 'application/json', 'Origin': origin})
            with client.open(request, timeout=3) as response:
                assert response.status==202
                stage=json.load(response)
            def verify(stage,code):
                body={'username':'synthetic-admin','challenge':stage['challenge'],'code':code}
                req=urllib.request.Request(origin+'/api/login',data=json.dumps(body).encode(),headers={'Content-Type':'application/json','Origin':origin})
                with client.open(req,timeout=3) as res:return json.load(res)
            if not restart:
                stage=verify(stage,invite)
                recovery=verify(stage,pyotp.TOTP(stage['secret']).now())['recovery']
            else:verify(stage,recovery.pop())
            deadline = time.monotonic() + 5
            while True:
                with client.open(origin + '/api/jobs', timeout=3) as response:
                    jobs = json.load(response)
                if jobs['total'] == 1:
                    break
                assert time.monotonic() < deadline
                time.sleep(.1)
            child.terminate()
            child.wait(timeout=12)
            child = None
        assert source.read_bytes() == before
        assert fixture.poll() is None  # Monitor shutdown never terminates the instance.
    finally:
        if child is not None and child.poll() is None:
            child.terminate()
            child.wait(timeout=12)
        fixture.terminate()
        fixture.wait(timeout=5)
