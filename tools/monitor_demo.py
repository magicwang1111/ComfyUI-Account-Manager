"""Create isolated synthetic monitor data and optional heartbeat processes.

Never point this helper at an existing account/scheduler directory. The random
demo credentials are saved outside the repository, never embedded in source.
"""
import argparse
import json
import math
import os
import secrets
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

WORKER = '''import argparse,os,sqlite3,time
p=argparse.ArgumentParser();p.add_argument('--port',type=int);p.add_argument('--database');a=p.parse_args()
while True:
    try:
        with sqlite3.connect(a.database,timeout=1) as db:
            db.execute('UPDATE scheduler_workers SET pid=?,last_heartbeat=? WHERE port=?',(os.getpid(),time.time(),a.port))
    except sqlite3.Error: pass
    time.sleep(2)
'''


def create(directory):
    import bcrypt
    from monitor.sampling import ResourceHistory
    from monitor.store import Store
    directory = Path(directory).resolve()
    if directory == ROOT or ROOT in directory.parents:
        raise ValueError('演示环境必须放在仓库外')
    directory.mkdir(parents=True, exist_ok=True)
    source, users, target = directory / 'scheduler.sqlite3', directory / 'users_db.json', directory / 'monitor.sqlite3'
    if any(p.exists() for p in (source, users, target)):
        raise ValueError('演示数据库已存在，请使用新目录或直接运行 --workers')
    password, ordinary = secrets.token_urlsafe(20), secrets.token_urlsafe(20)
    digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    accounts = {
        'demo-admin': {'username': 'monitor-admin', 'password': digest, 'admin': True},
        'demo-alice': {'username': '小林 · 设计组', 'password': bcrypt.hashpw(ordinary.encode(), bcrypt.gensalt()).decode()},
        'demo-bob': {'username': '小陈 · 视频组', 'password': digest},
        'demo-carol': {'username': '小周 · 研发组', 'password': digest},
        'demo-idle': {'username': '小许 · 暂无任务', 'password': digest},
    }
    users.write_text(json.dumps(accounts, ensure_ascii=False), encoding='utf-8')
    credentials = {'username': 'monitor-admin', 'password': password,
                   'ordinary_username': accounts['demo-alice']['username'], 'ordinary_password': ordinary}
    (directory / 'credentials.json').write_text(json.dumps(credentials, ensure_ascii=False), encoding='utf-8')
    (directory / 'login.txt').write_text('仅限本机合成演示环境\n地址：http://127.0.0.1:8191\n账号：monitor-admin\n密码：' + password + '\n', encoding='utf-8')
    now = time.time()
    with sqlite3.connect(source) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
        CREATE TABLE scheduler_jobs(sequence INTEGER PRIMARY KEY AUTOINCREMENT,prompt_id TEXT NOT NULL UNIQUE,
          owner_id TEXT NOT NULL,client_id TEXT,ingress_port INTEGER,worker_port INTEGER,priority REAL,
          payload TEXT,status TEXT,concurrency_limit INTEGER,submitted_at REAL,started_at REAL,
          finished_at REAL,heartbeat_at REAL,error TEXT,wait_round INTEGER DEFAULT 0,disk_wait TEXT);
        CREATE INDEX scheduler_jobs_status_priority ON scheduler_jobs(status,priority,sequence);
        CREATE INDEX scheduler_jobs_owner_status ON scheduler_jobs(owner_id,status);
        CREATE TABLE scheduler_workers(port INTEGER PRIMARY KEY,pid INTEGER,active_prompt_id TEXT,last_heartbeat REAL);
        CREATE TABLE scheduler_draining_workers(port INTEGER PRIMARY KEY);
        CREATE TABLE scheduler_cloud_calls(call_id TEXT PRIMARY KEY,prompt_id TEXT,owner_id TEXT,
          node_id TEXT,provider TEXT,state TEXT,provider_state TEXT);
        CREATE INDEX demo_cloud_prompt ON scheduler_cloud_calls(prompt_id,node_id);
        ''')
        for index in range(900):
            # 30 days of synthetic jobs plus a dense recent list.
            submitted = now - ((900-index)*90 if index >= 870 else (900-index)*2800)
            status = ('completed', 'completed', 'failed', 'completed', 'cancelled', 'worker_lost')[index % 6]
            owner = ('demo-alice', 'demo-bob', 'demo-carol', 'demo-deleted')[index % 4]
            elapsed = 45 + index % 240
            error = repr(('execution_error', {'node_id': '35', 'node_type': 'Gemini',
                          'provider': 'gemini', 'exception_type': 'RateLimitError',
                          'exception_message': 'HTTP status 429'})) if status == 'failed' else 'execution_success'
            db.execute('''INSERT INTO scheduler_jobs(prompt_id,owner_id,ingress_port,worker_port,priority,payload,
                status,submitted_at,started_at,finished_at,error,wait_round) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (f'demo-task-{index:05d}', owner, 8180 + index % 8, 8180 + (index+3) % 8,
                        index, '{}', status, submitted, submitted+10, submitted+elapsed, error, index % 3))
        for task, owner, status, port, elapsed, rounds in [
            ('demo-live-running', 'demo-alice', 'running', 8181, 120, 2),
            ('demo-live-queued', 'demo-bob', 'queued', None, 740, 0),
            ('demo-live-waiting', 'demo-carol', 'waiting', None, 400, 3),
        ]:
            db.execute('''INSERT INTO scheduler_jobs(prompt_id,owner_id,ingress_port,worker_port,priority,payload,
                status,submitted_at,started_at,wait_round) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                       (task, owner, 8180, port, 999, '{}', status, now-elapsed,
                        now-elapsed+5 if status != 'queued' else None, rounds))
        # Stable failure target for browser acceptance, with a secret that must disappear.
        db.execute('''INSERT INTO scheduler_jobs(prompt_id,owner_id,ingress_port,worker_port,priority,payload,
            status,submitted_at,started_at,finished_at,error,wait_round) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
                   ('demo-failure', 'demo-alice', 8182, 8185, 1000, '{}', 'failed', now-80, now-72,
                    now-5, repr(('execution_error', {'node_id': '35', 'node_type': 'Gemini',
                    'provider': 'gemini', 'exception_type': 'RateLimitError', 'exception_message':
                    'HTTP status 429 token=demo-private-marker prompt=never-export-this /private/example'})), 1))
        db.execute('INSERT INTO scheduler_cloud_calls VALUES(?,?,?,?,?,?,?)',
                   ('demo-call', 'demo-failure', 'demo-alice', '35', 'gemini', 'failed', 'failed'))
        for port in range(8180, 8187):
            db.execute('INSERT INTO scheduler_workers VALUES(?,?,?,?)',
                       (port, 99999999, 'demo-live-running' if port == 8181 else None, now-120))
        db.execute('INSERT INTO scheduler_draining_workers VALUES(8185)')
    Store(target)
    history = ResourceHistory(target, interval=60)
    start = int((now-6*3600)//60)*60
    for step in range(361):
        at = start + step*60
        busy = 2 + (step//8)%3
        snapshot = dict(at=at, host=dict(cpu_percent=20+18*math.sin(step/15)**2,
            memory_percent=42+5*math.sin(step/25), memory_used=14*1024**3, memory_available=18*1024**3,
            swap_percent=2, disks=[{'free': (350-step*.01)*1024**3}]),
            counts={'queued': step%7, 'running': busy, 'waiting': step%4},
            instances=[dict(port=port, connection='online', work_state='busy' if port-8180<busy else 'idle',
                identity_verified=True, owner_id=('demo-alice' if port%2 else 'demo-bob'),
                cpu_percent=12, rss_bytes=2*1024**3) for port in range(8180,8188)])
        history.observe(snapshot)
    history.flush()
    history.cleanup(now)
    for path in (source, users, target, directory/'credentials.json', directory/'login.txt'):
        try:
            path.chmod(0o600)
        except OSError:
            pass
    print('合成数据已生成；临时凭据保存在指定目录的 login.txt。')


def workers(directory):
    directory = Path(directory).resolve()
    worker_dir = directory / 'ComfyUI-demo'
    worker_dir.mkdir(exist_ok=True)
    worker = worker_dir / 'main.py'
    worker.write_text(WORKER, encoding='utf-8')
    children = []
    try:
        for port in range(8180, 8186):
            options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}
            children.append(subprocess.Popen([sys.executable, str(worker), '--port', str(port),
                                               '--database', str(directory/'scheduler.sqlite3')], **options))
        print('合成心跳进程运行中；不会连接任何 ComfyUI 或云端 API。', flush=True)
        while all(child.poll() is None for child in children):
            time.sleep(2)
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--workers', action='store_true')
    args = parser.parse_args()
    workers(args.directory) if args.workers else create(args.directory)
