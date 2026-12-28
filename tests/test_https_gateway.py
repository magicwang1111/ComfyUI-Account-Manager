"""Two TLS services plus a real, isolated loopback backend with synthetic accounts."""
import contextvars
import json
import secrets
import time
from contextlib import AsyncExitStack

import bcrypt
import pyotp
import pytest
from aiohttp import ClientSession, CookieJar, web
from aiohttp.test_utils import TestServer, unused_port
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from monitor.config import Config
from monitor.https import gateway_app, admin_app
from monitor.security.admin import write_policy
from monitor.security.http import api_guard
from test_api_keys import tls_pair
from test_security_http import application, prepare


@pytest.mark.asyncio
async def test_https_stack(tmp_path):
    users,password,store,invite = prepare(tmp_path)
    accounts = json.loads(users.read_text())
    accounts['admin']=dict(username='admin',admin=True,password=bcrypt.hashpw(password.encode(),bcrypt.gensalt(4)).decode())
    users.write_text(json.dumps(accounts))
    (store.key_file.parent/'gateway.key').write_bytes(Fernet.generate_key())
    admin = pyotp.TOTP(pyotp.random_base32())
    with store.db(True) as db:
        write_policy(db,'',dict(programmatic_api_enabled=True))
        db.execute("INSERT INTO factors VALUES('admin',?,0,0,0)",(store.seal('admin',admin.secret),))
    tls,client_tls,_,_ = tls_pair(tmp_path)
    console_port,api_port=unused_port(),unused_port()
    config=Config(tmp_path/'scheduler.sqlite3',users,tmp_path/'console.sqlite3',port=console_port,tls_cert='test',tls_key='test')
    backend,auth=application(users,secrets.token_hex(32),8187)
    auth.access_control.api_identity=contextvars.ContextVar('identity')
    auth.api_guard=api_guard(store,auth.users_db,auth.access_control)
    @web.middleware
    async def echo(request,handler):
        if request.path=='/am/api/prompt':
            assert request['user_id']=='u'
            return web.json_response(await request.json())
        return await handler(request)
    backend.middlewares.append(echo)
    worker=TestServer(backend,port=8187)
    console=TestServer(admin_app(config,AESGCM(secrets.token_bytes(32))),scheme='https',port=console_port)
    gateway=TestServer(gateway_app(store,f'127.0.0.1:{api_port}'),scheme='https',port=api_port)
    async with AsyncExitStack() as stack:
        for server in (worker,console,gateway):
            await server.start_server(ssl=None if server is worker else tls)
            stack.push_async_callback(server.close)
        staff=await stack.enter_async_context(ClientSession(cookie_jar=CookieJar(unsafe=True)))
        manager=await stack.enter_async_context(ClientSession(cookie_jar=CookieJar(unsafe=True)))
        async def login(**data):
            return await (await staff.post(worker.make_url('/login'),data=dict(username='alice',**data))).json()
        first=await login(password=password)
        bind=await login(challenge=first['challenge'],code=invite)
        otp=pyotp.TOTP(bind['secret'])
        assert (await login(challenge=bind['challenge'],code=otp.at(time.time()-30)))['authenticated']
        assert (await staff.get(worker.make_url('/am/api-request'))).status==403
        async def post(client,path,**data):
            r=await client.post(console.make_url(path),ssl=client_tls,headers={'Origin':config.origin},json=data)
            assert r.status in (200,202), (r.status,await r.text())
            return await r.json()
        path = '/apply/8187/request'
        async def apply_status(**data):
            async with staff.post(console.make_url(path), ssl=client_tls,
                                  headers={'Origin': config.origin}, json=data) as r:
                return r.status
        assert await apply_status(action='apply', scopes=['jobs'], otp=otp.now()) == 400
        assert await apply_status(action='apply', otp=otp.at(time.time()-30)) == 403
        result = await post(staff, path, action='apply', otp=otp.now())
        assert result['secret']
        status = await (await staff.get(console.make_url(path), ssl=client_tls)).json()
        assert status['state'] == 'claimed' and 'secret' not in status
        assert status['ip'] == '127.0.0.1' and status['port'] == 8187
        assert set(status['scopes']) == {'upload','submit','jobs','history','download'}
        assert await apply_status(action='apply', otp=otp.at(time.time()+30)) == 409
        challenge=await post(manager,'/api/login',username='admin',password=password)
        await post(manager,'/api/login',username='admin',challenge=challenge['challenge'],code=admin.at(time.time()-30))
        key=(await post(manager,'/api/security',action='api_reveal',uid='u',id=result['key_id'],otp=admin.now()))['secret']
        assert key == result['secret']
        assert key == (await post(manager,'/api/security',action='api_reveal',uid='u',id=result['key_id'],otp=admin.at(time.time()+30)))['secret']
        assert key not in await (await manager.get(console.make_url('/api/security'),ssl=client_tls)).text()
        headers={'Authorization':'Bearer '+key}
        assert (await staff.get(worker.make_url('/api/jobs'),headers=headers)).status==403
        assert (await staff.get(gateway.make_url('/api/jobs?limit=3'),ssl=client_tls,headers=headers)).status==200
        assert (await staff.get(gateway.make_url('/api/security'),ssl=client_tls,headers=headers)).status==404
        body={'prompt':{'demo':{}}}
        result=await staff.post(gateway.make_url('/am/api/prompt'),ssl=client_tls,headers=headers,json=body)
        assert result.status==200 and await result.json()==body
