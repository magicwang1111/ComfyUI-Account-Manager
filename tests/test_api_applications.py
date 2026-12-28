import asyncio
import contextvars
import json
import secrets
import ssl
import time

import pyotp
import pytest
from aiohttp import ClientSession, CookieJar
from aiohttp.test_utils import TestServer

from monitor.security import Denied, Store
from monitor.security.admin import action, report, write_policy
from monitor.security.api_keys import revoke_all
from monitor.security.applications import process
from monitor.security.http import api_guard
from test_api_keys import tls_pair
from test_security_http import application, prepare


@pytest.mark.asyncio
async def test_request_to_first_call(tmp_path, monkeypatch):
    users, password, store, invite = prepare(tmp_path)
    server_tls, client_tls, pem, fingerprint = tls_pair(tmp_path)
    ctx = dict(ip='127.0.0.1', peer='127.0.0.1', port=8191, secure=True)
    accounts = {'u': dict(username='alice', admin=False), 'a': dict(username='admin', admin=True)}
    admin = pyotp.TOTP(pyotp.random_base32())
    with store.db(True) as db:
        write_policy(db, '', {'programmatic_api_enabled': True})
        db.execute("INSERT INTO sessions VALUES('sid','a','admin',1,'','127.0.0.1','8191',0,0,?,0)", (time.time()+600,))
        db.execute("INSERT INTO factors VALUES('a',?,0,0,0)", (store.seal('a', admin.secret),))
    original = Store.context
    def context(self, request):
        result = original(self, request)
        result['port'] = 8180
        return result
    monkeypatch.setattr(Store, 'context', context)
    app, auth = application(users, secrets.token_hex(32), 8180)
    auth.access_control.api_identity = contextvars.ContextVar('identity')
    auth.api_guard = api_guard(Store(users), auth.users_db, auth.access_control)
    server = TestServer(app, scheme='https')
    await server.start_server(ssl=server_tls)
    try:
        async with ClientSession(cookie_jar=CookieJar(unsafe=True)) as client:
            origin = str(server.make_url('/')).rstrip('/')
            url = server.make_url('/am/api-request')
            async def login(**data):
                r = await client.post(server.make_url('/login'), ssl=client_tls, data=dict(username='alice', **data))
                return await r.json()
            async def post(data, source=origin):
                return await client.post(url, ssl=client_tls, json=data, headers={'Origin': source})
            assert (await client.get(url, ssl=client_tls)).status == 401
            first = await login(password=password)
            bind = await login(challenge=first['challenge'], code=invite)
            otp = pyotp.TOTP(bind['secret'])
            assert (await login(challenge=bind['challenge'], code=otp.at(time.time()-30)))['authenticated']
            plain = ssl.create_default_context(cadata=pem.decode())
            assert (await client.get(url, ssl=plain)).status == 403
            apply = dict(action='apply', label='office', scopes=['jobs', 'submit'], otp=otp.now())
            assert (await post(apply, 'https://other.invalid')).status == 403
            assert (await post(dict(apply, uid='a'))).status == 400
            assert (await post(dict(apply, otp='bad'))).status == 403
            response = await post(apply)
            assert response.status == 200, await response.text()
            rid = (await response.json())['id']
            assert (await post(apply)).status == 409
            row = report(store, accounts)['api_requests'][0]
            assert row['fingerprint'] == fingerprint and row['port'] == 8180 and 'stamp' not in row
            claim = dict(action='claim', id=rid, otp=otp.at(time.time()+30))
            assert (await post(claim)).status == 409
            approval = dict(action='api_approve_request', uid='u', id=rid, scopes=['jobs'], otp=admin.now())
            def decide(data):
                return action(Store(users), accounts, ctx, 'a', 'sid', data)
            assert decide(dict(approval, otp='invalid'))['status'] == 403
            with pytest.raises(Denied):
                decide(dict(approval, scopes=['download']))
            assert 'secret' not in decide(approval)
            assert not report(store, accounts)['api_keys']
            assert (await (await client.get(url, ssl=client_tls)).json())['state'] == 'approved'
            sid = next(s['id'] for s in report(store, accounts)['sessions'] if s['uid']=='u')
            for ip, port, fp in [('127.0.0.2',8180,fingerprint), ('127.0.0.1',8181,fingerprint), ('127.0.0.1',8180,'0'*64)]:
                with pytest.raises(Denied):
                    process(store, 'u', sid, dict(ctx, ip=ip, port=port), fp, claim)
            results = await asyncio.gather(post(claim), post(claim))
            assert sorted(r.status for r in results) == [200, 409]
            response = next(r for r in results if r.status == 200)
            assert response.headers['Cache-Control'] == 'no-store'
            key = (await response.json())['secret']
            entry = report(store, accounts)['api_requests'][0]
            assert entry['state'] == 'claimed' and entry['key_id'] == row['key_id']
            assert key.startswith('am_live_' + row['key_id'] + '.')
            assert (await (await client.get(url, ssl=client_tls)).json())['key_id'] == row['key_id']
            assert key not in json.dumps(report(store, accounts)) and key.encode() not in store.file.read_bytes()
            headers = {'Authorization': 'Bearer '+key}
            assert (await client.get(server.make_url('/api/jobs'), ssl=client_tls, headers=headers)).status == 200
            assert (await client.post(server.make_url('/am/api/prompt'), ssl=client_tls, headers=headers)).status == 403
            with store.db(True) as db:
                revoke_all(db, 'u')
            assert (await client.get(server.make_url('/api/jobs'), ssl=client_tls, headers=headers)).status == 401
    finally:
        await server.close()


@pytest.mark.parametrize('outcome', ['reject','cancel','expire','revoke_all','browser_revoke','disable','retract'])
def test_closed_requests_cannot_issue(tmp_path, outcome):
    from monitor.security.applications import decide
    _, _, store, _ = prepare(tmp_path)
    now = time.time()
    user = pyotp.TOTP(pyotp.random_base32())
    ctx = dict(ip='127.0.0.1', peer='127.0.0.1', port=8180, secure=True)
    with store.db(True) as db:
        db.execute("INSERT INTO sessions VALUES('sid','u','alice',0,'browser','127.0.0.1','8180',0,0,?,0)", (now+600,))
        db.execute("INSERT INTO devices VALUES('browser','u','alice','test','127.0.0.1',?,?,?,'active','proof','','')", (now,now+600,now))
        db.execute("INSERT INTO authenticated VALUES('sid','stamp',1)")
        db.execute("INSERT INTO factors VALUES('u',?,0,0,0)", (store.seal('u', user.secret),))
    def staff(**payload):
        return process(store, 'u', 'sid', ctx, 'a'*64, payload)
    rid = staff(action='apply',label='demo',scopes=['jobs'],otp=user.now())['id']
    reject = dict(action='api_reject_request', id=rid)
    if outcome == 'cancel':
        staff(action='cancel', id=rid)
    elif outcome == 'reject':
        with store.db(True) as db:
            decide(store, db, 'u', reject)
    else:
        with store.db(True) as db:
            decide(store, db, 'u', dict(action='api_approve_request',id=rid,scopes=['jobs']))
            if outcome == 'expire':
                db.execute('UPDATE api_requests SET until=0')
            if outcome == 'revoke_all':
                revoke_all(db, 'u')
            if outcome == 'browser_revoke':
                store.decide(db, 'admin', 'browser', 'revoke')
            if outcome == 'disable':
                write_policy(db, 'u', dict(program=False))
            if outcome == 'retract':
                decide(store, db, 'u', reject)
    with pytest.raises(Denied):
        staff(action='claim',id=rid,otp=user.at(time.time()+30))
    assert not report(store, {})['api_keys']


@pytest.mark.asyncio
@pytest.mark.parametrize('port', range(8180, 8188))
async def test_lan_application(tmp_path, port):
    from unittest.mock import AsyncMock, Mock
    from aiohttp.test_utils import make_mocked_request
    from monitor.security.applications import endpoint, decide
    from monitor.security.api_keys import manage

    _, _, store, _ = prepare(tmp_path)
    now = time.time()
    ip = '172.16.4.35'
    host = f'172.16.4.220:{port}'
    ctx = dict(ip=ip, peer=ip, port=port, secure=False)
    user = pyotp.TOTP(pyotp.random_base32())
    with store.db(True) as db:
        db.execute("INSERT INTO sessions VALUES('sid','u','alice',0,'browser',?,?,0,0,?,0)", (ip,str(port),now+600))
        db.execute("INSERT INTO devices VALUES('browser','u','alice','test',?,?,?,?,'active','proof','','')", (ip,now,now+600,now))
        db.execute("INSERT INTO authenticated VALUES('sid','stamp',1)")
        db.execute("INSERT INTO factors VALUES('u',?,0,0,0)", (store.seal('u',user.secret),))

    async def call(data=None, origin='http://'+host, authority=host):
        transport = Mock()
        transport.get_extra_info.return_value = ('172.16.4.220',port)
        headers = {'Host':authority, 'Origin':origin, 'Content-Type':'application/json',
                   'Content-Length':str(len(json.dumps(data)))}
        request = make_mocked_request('POST' if data else 'GET','/am/api-request',headers=headers,transport=transport)
        request.update(security=ctx, am_browser_sid='sid', user_id='u')
        request.json = AsyncMock(return_value=data)
        return json.loads((await endpoint(store)(request)).body)

    assert (await call())['certificate'] == ''
    apply = dict(action='apply', label='office', scopes=['jobs'], otp=user.now())
    with pytest.raises(Denied):
        await call(apply, origin='http://172.16.4.220:8191')
    with pytest.raises(Denied):
        await call(authority='172.16.4.220:8179')
    rid = (await call(apply))['id']
    assert (await call())['state'] == 'pending'
    if port == 8180:
        await call(dict(action='cancel',id=rid))
        assert (await call())['state'] == 'cancelled'
        return
    approval = dict(action='api_approve_request',id=rid,scopes=['jobs'])
    with pytest.raises(Denied), store.db(True) as db:
        decide(store,db,'u',approval)
    with store.db(True) as db:
        device = manage(store,db,'u',dict(action='api_device',label='employee',fingerprint='a'*64))['id']
        decide(store,db,'u',dict(approval,device=device))
    assert (await call())['state'] == 'approved'
    claim = dict(action='claim',id=rid,otp=user.at(time.time()+30))
    with pytest.raises(Denied):
        await call(claim)
    with pytest.raises(Denied):
        process(store,'u','sid',dict(ctx,secure=True),'b'*64,claim)
    assert 'secret' in process(store,'u','sid',dict(ctx,secure=True),'a'*64,claim)
    assert (await call())['state'] == 'claimed'
