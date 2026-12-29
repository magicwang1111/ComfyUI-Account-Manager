"""Real aiohttp TCP requests against synthetic data; no paid APIs."""
import asyncio
import json
import secrets
import sqlite3
import sys
import time
from pathlib import Path

import bcrypt
import pytest
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

from monitor.api import STATE, create_app, csv_value
from monitor.auth import Auth, AuthError, COOKIE
from monitor.config import Config
from monitor.config import parse_args
from monitor.locking import MonitorLock


def fixture_files(root):
    source, users, target = root / 'source.db', root / 'accounts.json', root / 'monitor.db'
    password = secrets.token_urlsafe(18)
    digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()
    records = {'a': {'username': 'admin', 'password': digest, 'admin': True},
               'b': {'username': 'normal', 'password': digest},
               'c': {'username': '=FORMULA()', 'password': digest}}
    users.write_text(json.dumps(records), encoding='utf-8')
    with sqlite3.connect(source) as db:
        db.executescript('''
          CREATE TABLE scheduler_jobs(sequence INTEGER PRIMARY KEY,prompt_id TEXT UNIQUE,
             owner_id TEXT,status TEXT,submitted_at REAL,started_at REAL,finished_at REAL,
             ingress_port INTEGER,worker_port INTEGER,wait_round INTEGER,error TEXT,payload TEXT);
          CREATE INDEX scheduler_jobs_status_priority ON scheduler_jobs(status,sequence);
          CREATE TABLE scheduler_workers(port INTEGER PRIMARY KEY,pid INTEGER,
             active_prompt_id TEXT,last_heartbeat REAL);
        ''')
        db.execute('INSERT INTO scheduler_jobs VALUES(1,?,?,?,?,?,?,?,?,?,?,?)',
                   ('safe-id', 'c', 'failed', time.time()-60, time.time()-55, time.time()-1,
                    8180, 8181, 1, repr(('execution_error', {'node_id': '35', 'node_type': 'Gemini',
                         'exception_type': 'RateLimitError', 'exception_message':
                         'status 429 API_KEY=DO_NOT_LEAK /private/file prompt=<script>alert(1)</script>'})),
                    'LARGE_PRIVATE_WORKFLOW'))
    db.close()
    return source, users, target, records, password


async def client_for(root):
    source, users, target, records, password = fixture_files(root)
    config = Config(source, users, target)
    app = create_app(config, background=False)
    app[STATE].syncer.tick()
    app[STATE].snapshot = app[STATE].sample_once()
    client = TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True))
    await client.start_server()
    config.port = client.server.port
    return client, app[STATE], records, password


async def signin(client,state,password,username='admin',headers=None):
    import pyotp
    headers=headers or {'Origin':state.config.origin}
    async def post(**kw):
        return await client.post('/api/login',json=dict(username=username,**kw),headers=headers)
    state.security.provision()
    response=await post(password=password)
    if response.status!=202:return response
    assert not response.cookies.get(COOKIE)
    data=await response.json()
    if data['stage']=='invite':
        state.security.provision()
        with state.security.db(True) as db:
            # Console issues the invite before a fresh password challenge.
            uid=next(k for k,v in json.loads(state.config.users.read_text()).items() if v['username']==username)
            invite=state.security.invite(db,uid)
        data=await (await post(password=password)).json()
        data=await (await post(challenge=data['challenge'],code=invite)).json()
    if data['stage']=='bind':
        state.test_otp=pyotp.TOTP(data['secret'])
        response=await post(challenge=data['challenge'],code=state.test_otp.now())
        state.test_codes=(await response.json())['recovery']
        return response
    return await post(challenge=data['challenge'],code=state.test_codes.pop())


@pytest.mark.asyncio
async def test_cancel_and_recovery_detail_only_returns_public_fields_to_admin(tmp_path):
    client, state, _, password = await client_for(tmp_path)
    try:
        with sqlite3.connect(state.config.scheduler) as db:
            db.executescript("""
                CREATE TABLE scheduler_cancel_requests(sequence,prompt_id,owner_id,actor_id,is_admin,
                    requested_at,route,peer,ingress_port,worker_port,previous_status);
                INSERT INTO scheduler_cancel_requests VALUES(1,'safe-id','c','a',1,100,'interrupt','127.0.0.1',8180,8181,'running');
                CREATE TABLE scheduler_api_recovery(prompt_id,node_id,provider,task_id,state,created_at,credentials,result_urls);
                INSERT INTO scheduler_api_recovery VALUES('safe-id','56','ark','task-1','recovered',101,'private-secret','private-url');
            """)
        assert (await client.get('/api/jobs/safe-id')).status == 401
        await signin(client, state, password)
        detail = await (await client.get('/api/jobs/safe-id')).json()
        assert detail['cancel_requests'][0]['username'] == 'admin'
        assert detail['cancel_requests'][0]['worker_port'] == 8181
        assert detail['api_recovery'] == [dict(node_id='56', provider='ark', task_id='task-1', state='recovered')]
        assert 'private-secret' not in str(detail) and 'private-url' not in str(detail)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_failure_message_api_is_admin_only_bounded_and_not_exported(tmp_path):
    client, state, records, password = await client_for(tmp_path)
    try:
        assert (await client.get('/api/jobs/safe-id')).status == 401
        assert (await signin(client, state, password)).status == 200
        message = 'An unfamiliar error occurred. ' * 40
        with sqlite3.connect(state.config.scheduler) as db:
            db.execute('UPDATE scheduler_jobs SET error=?', (json.dumps(['execution_error', {
                'exception_message': message + ' API_KEY=must-not-leak', 'exception_type': 'RuntimeError'}]),))
        state.syncer.reconcile_seconds = 0
        state.syncer.tick()
        detail = await (await client.get('/api/jobs/safe-id')).json()
        assert detail['error_message'] == message.rstrip()
        assert detail['exception_type'] == 'RuntimeError'
        listing = await (await client.get('/api/jobs')).json()
        row = listing['items'][0]
        assert 'error_message' not in row and len(row['error_preview']) <= 241
        overview = await (await client.get('/api/overview')).text()
        exported = await (await client.get('/api/export.csv')).text()
        users_exported = await (await client.get('/api/export.csv?kind=users')).text()
        assert 'An unfamiliar error' not in exported
        assert 'An unfamiliar error' not in users_exported and 'error_preview' not in users_exported
        assert 'must-not-leak' not in json.dumps(detail) + json.dumps(listing) + overview + exported
        records['a']['admin'] = False
        state.config.users.write_text(json.dumps(records), encoding='utf-8')
        assert (await client.get('/api/jobs/safe-id')).status in (401, 403)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_connection_page_reuses_admin_security_and_redacted_snapshots(tmp_path):
    client, state, records, password = await client_for(tmp_path)
    try:
        for path in ('/resources', '/api/connections', '/api/connections/history', '/am/monitor/ui.js'):
            assert (await client.get(path)).status == 401
        await signin(client, state, password)
        assert (await client.get('/resources')).status == 200
        assert (await client.get('/am/monitor/ui.js')).status == 200
        data = await (await client.get('/api/connections')).json()
        assert len(data['instances']) == 8
        assert all(row['stale'] for row in data['instances'])
        assert (await client.get('/api/connections/history?hours=999999')).status == 400
        assert (await client.get('/am/monitor/secrets')).status == 404
        records['a']['admin'] = False
        state.config.users.write_text(json.dumps(records), encoding='utf-8')
        assert (await client.get('/api/connections')).status in (401, 403)
    finally:
        await client.close()


def test_explicit_internal_http_configuration(tmp_path):
    args = ['--scheduler', str(tmp_path/'source'), '--users', str(tmp_path/'users'),
            '--database', str(tmp_path/'monitor'), '--host', '172.16.4.220']
    with pytest.raises(SystemExit):
        parse_args(args)
    config = parse_args(args + ['--allow-insecure-http'])
    assert config.origin == 'http://172.16.4.220:8191'
    assert not config.secure_cookie
    assert Config(tmp_path/'source', tmp_path/'users', tmp_path/'monitor',
                  host='172.16.4.220', tls_cert='cert', tls_key='key').validate().secure_cookie


@pytest.mark.asyncio
async def test_internal_http_retains_auth_host_and_origin_checks(tmp_path):
    client, state, records, password = await client_for(tmp_path)
    try:
        state.config.host = '172.16.4.220'
        state.config.allow_insecure_http = True
        state.config.validate()
        headers = {'Host': f'172.16.4.220:{state.config.port}', 'Origin': state.config.origin}
        assert (await client.get('/api/overview', headers=headers)).status == 401
        assert (await client.post('/api/login', headers=headers,
            json={'username': 'normal', 'password': password})).status == 403
        response = await signin(client,state,password,headers=headers)
        assert response.status == 200
        assert not response.cookies[COOKIE]['secure']
        assert (await client.get('/api/overview', headers=headers)).status == 200
        assert (await client.get('/api/overview', headers={'Host': 'evil.invalid'})).status == 400
        assert (await client.post('/api/logout', headers={**headers, 'Origin': 'http://evil.invalid'})).status == 403
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_routes_auth_csv_and_injection(tmp_path):
    client, state, records, password = await client_for(tmp_path)
    try:
        assert (await client.get('/login')).status == 200
        for route in ('/api/session', '/api/overview', '/api/jobs', '/api/jobs/safe-id',
                      '/api/users', '/api/series', '/api/export.csv', '/static/app.js', '/static/app.css'):
            assert (await client.get(route)).status == 401, route
        assert (await client.get('/', allow_redirects=False)).status == 302
        assert (await signin(client, state, password, 'normal')).status == 403
        assert (await client.post('/api/login', json={'username': 'admin', 'password': password})).status == 403
        assert (await client.get('/api/jobs', headers={'Authorization': 'Bearer delegated-token',
                                                       'Cookie': 'jwt_token=delegated-token'})).status == 401
        response = await signin(client, state, password)
        assert response.status == 200
        cookie = response.cookies[COOKIE]
        assert cookie['httponly'] and cookie['samesite'] == 'Strict' and cookie['path'] == '/'
        assert 'jwt_token' not in response.cookies
        for route in ('/', '/api/overview', '/api/jobs', '/api/jobs/safe-id', '/api/users', '/api/series'):
            response = await client.get(route)
            assert response.status == 200, (route, await response.text())
            text = await response.text()
            assert all(secret not in text for secret in ('DO_NOT_LEAK', 'LARGE_PRIVATE_WORKFLOW', '/private/file', '<script>alert'))
            assert response.headers['Cache-Control'] == 'no-store'
            assert 'Access-Control-Allow-Origin' not in response.headers
        assert (await client.get('/api/jobs', params={'status': "failed'); DROP TABLE jobs;--"})).status == 400
        response = await client.get('/api/jobs', params={'owner_id': "' OR 1=1 --"})
        assert (await response.json())['items'] == []
        assert (await client.get('/api/jobs/unknown')).status == 404
        response = await client.get('/api/export.csv')
        body = await response.read()
        assert response.status == 200 and body.startswith(b'\xef\xbb\xbf')
        assert "'=FORMULA()" in body.decode('utf-8-sig')
        assert b'DO_NOT_LEAK' not in body
        assert (await client.get('/api/jobs', headers={'Host': 'evil.invalid'})).status == 400
        assert (await client.post('/api/logout', headers={'Origin': 'https://evil.invalid'})).status == 403
        # Invalid origin deletes client cookie but must not validate an attacker.
        await signin(client, state, password)
        assert (await client.post('/api/logout', headers={'Origin': state.config.origin})).status == 200
        assert (await client.get('/api/jobs')).status == 401
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['revoke', 'delete', 'password', 'corrupt', 'expire'])
async def test_live_revocation_and_account_read_failure(tmp_path, change):
    client, state, records, password = await client_for(tmp_path)
    try:
        assert (await signin(client, state, password)).status == 200
        if change == 'revoke':
            records['a']['admin'] = False
        elif change == 'delete':
            del records['a']
        elif change == 'password':
            records['a']['password'] = bcrypt.hashpw(b'changed', bcrypt.gensalt(rounds=4)).decode()
        elif change == 'expire':
            for session in state.auth.sessions.values():
                session['expires'] = 0
        state.config.users.write_text('{' if change == 'corrupt' else json.dumps(records), encoding='utf-8')
        for route in ('/api/jobs/safe-id', '/api/export.csv', '/static/app.js'):
            assert (await client.get(route)).status in (401, 403, 503)
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_rate_limits_forged_cookie_and_restart(tmp_path):
    client, state, records, password = await client_for(tmp_path)
    try:
        for _ in range(5):
            assert (await signin(client, state, 'incorrect')).status == 401
        assert (await signin(client, state, password)).status == 429
        assert (await client.get('/api/jobs', headers={'Cookie': COOKIE + '=forged'})).status == 401
        fresh = Auth(state.config.users)
        token, _ = fresh.login('admin', password, 'local')
        with pytest.raises(AuthError):
            state.auth.validate(token)
    finally:
        await client.close()


def test_config_collision_secure_binding_and_lock(tmp_path):
    source, users, target, _, _ = fixture_files(tmp_path)
    with pytest.raises(ValueError):
        Config(source, users, source).validate()
    with pytest.raises(ValueError):
        Config(source, users, target, host='0.0.0.0').validate()
    with MonitorLock(source, target):
        with pytest.raises(RuntimeError):
            with MonitorLock(source, tmp_path / 'other.db'):
                pass
    with MonitorLock(source, target):
        pass
    assert 'torch' not in sys.modules and 'server' not in sys.modules


@pytest.mark.parametrize('value', ['=SUM(1)', ' \t=SUM(1)', '\r+1', '\ufeff@cmd', '-1', '+cmd', '\u00a0=1', '\u2003+1', '\u200b@cmd'])
def test_csv_formula_prefixes(value):
    assert csv_value(value).startswith("'")


def test_legacy_bcrypt_long_password_remains_verifiable(tmp_path):
    password = secrets.token_urlsafe(80)
    digest = bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt(rounds=4)).decode()
    path = tmp_path/'accounts.json'
    path.write_text(json.dumps({'a': {'username': 'admin', 'password': digest, 'admin': True}}))
    token, user = Auth(path).login('admin', password, 'test')
    assert token and user['id'] == 'a'


@pytest.mark.asyncio
async def test_source_replacement_pauses_live_attribution(tmp_path):
    client, state, records, password = await client_for(tmp_path)
    try:
        original_identity = state.source_identity
        previous_success = state.snapshot['last_success_at']
        replacement = tmp_path/'replacement.db'
        # A replacement with the same schema and rows still has new identity.
        replacement.write_bytes(state.config.scheduler.read_bytes())
        replacement.replace(state.config.scheduler)
        assert state.source.identity() != original_identity
        snapshot = state.sample_once()
        assert snapshot['counts'] is None and snapshot['active_jobs'] == []
        assert snapshot['last_success_at'] == previous_success
        assert all(row['connection'] == 'unknown' and row['owner_id'] is None for row in snapshot['instances'])
        assert state.source_changed and snapshot['error_code'] == 'source_changed'
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_sample_loop_buffers_until_minute_and_flushes_on_close(tmp_path, monkeypatch):
    client, state, _, _ = await client_for(tmp_path)
    snapshot = state.snapshot
    minute = int(snapshot['at'] // 60) * 60 + 60
    def sample(at):
        monkeypatch.setattr(state.collector, 'sample', lambda: dict(snapshot, at=at))
        state.sample_once()
    try:
        sample(minute)
        for second in range(5, 60, 5):
            sample(minute + second)
        with sqlite3.connect(state.config.database) as db:
            assert not db.execute('SELECT 1 FROM host_minute WHERE bucket=?', (minute,)).fetchone()
            sample(minute + 60)
            assert db.execute('SELECT samples FROM host_minute WHERE bucket=?', (minute,)).fetchone() == (12,)
            sample(minute + 65)
        db.close()
    finally:
        await client.close()
    with sqlite3.connect(state.config.database) as db:
        assert db.execute('SELECT samples FROM host_minute WHERE bucket=?', (minute + 60,)).fetchone() == (1,)
    db.close()


@pytest.mark.asyncio
async def test_admin_workbench_without_node_management(tmp_path):
    client, state, _, password = await client_for(tmp_path)
    try:
        assert (await signin(client, state, password)).status == 200
        page = await (await client.get('/')).text()
        assert '#nodes' not in page and '#accounts' in page and '#security' in page
        for path in ('/nodes', '/api/nodes', '/static/nodes.js', '/static/nodes.css'):
            assert (await client.get(path)).status == 404
    finally:
        await client.close()
