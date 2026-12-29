"""Run explicitly in an isolated Linux network with nginx, never against 220."""
import asyncio
from contextlib import AsyncExitStack
import contextvars
import hashlib
import json
import statistics
import os
import secrets
import ssl
import subprocess
import time

from aiohttp import ClientSession, CookieJar, TCPConnector, web
from aiohttp.test_utils import TestServer
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import pyotp
import pytest

from monitor.api import create_app
from monitor.config import Config
from monitor.https import admin_app, gateway_app
from monitor.security.admin import write_policy
from monitor.security.http import api_guard
from test_api_keys import tls_pair
from test_security_http import application, prepare
from tools.deploy_https_proxy import ROOT, load, render


@pytest.fixture(autouse=True)
def isolated_network():
    import socket
    assert {name for _,name in socket.if_nameindex()} == {'lo'}, 'use tools/validate_ingress.sh'
    assert os.geteuid() != 0, 'run as an unprivileged user'


@pytest.mark.asyncio
async def test_ingress(tmp_path, monkeypatch, request):
    config = tmp_path/'ingress.json'
    settings = json.loads((ROOT/'deploy/220/ingress.example.json').read_text())
    settings.update(staff=['127.0.0.1/32'], management=['127.0.0.3/32'], clients=['127.0.0.1/32'])
    config.write_text(json.dumps(settings))
    cfg = load(config)
    from monitor.ingress import current
    monkeypatch.setenv('AM_INGRESS',str(config))
    current.cache_clear()
    request.addfinalizer(current.cache_clear)
    users,password,store,invite = prepare(tmp_path)
    (store.key_file.parent/'gateway.key').write_bytes(Fernet.generate_key())
    with store.db(True) as db:
        write_policy(db,'',dict(programmatic_api_enabled=True,max_sessions=4))
    _,_,pem,_ = tls_pair(tmp_path)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(tmp_path/'pair.pem')
    trusted = ssl.create_default_context(cadata=pem.decode())
    site = tmp_path/'nginx.conf'
    text = render(cfg).replace('/etc/comfy-https/server.crt','pair.pem').replace('/etc/comfy-https/server.key','pair.pem')
    text = text.replace('/run/comfy-ingress.pid','nginx.pid').replace('/var/log/nginx/comfy-ingress.log','access.log')
    temps = ''.join(f'{kind}_temp_path {kind};\n' for kind in ('proxy','client_body','uwsgi','fastcgi','scgi'))
    site.write_text(text.replace('http {','http {\n'+temps))
    cmd = [os.getenv('AM_NGINX','nginx'),'-e','stderr','-p',str(tmp_path)+'/', '-c',str(site)]
    subprocess.run(cmd+['-t'],check=True)
    async with AsyncExitStack() as stack:
        async def serve(app,port,context=None):
            server = TestServer(app,host=cfg.host,port=port)
            await server.start_server(ssl=context)
            stack.push_async_callback(server.close)

        async def media(request):
            return web.FileResponse(tmp_path/'sample.bin')

        async def binary(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                await ws.send_bytes(message.data)
            return ws

        from test_asset_routing import load as module
        signer = module('internal_api').InternalSigner(tmp_path/'internal.test')
        routes = module('distributed_routes').DistributedRoutes(None,signer,None,8180,60)
        async def relay(request):
            status,payload = await routes._fetch_json(request,8187,'/history/example')
            return web.json_response(payload,status=status)

        finished = []
        async def receive(request):
            sha = hashlib.sha256()
            length = 0
            async for chunk in request.content.iter_chunked(256*1024):
                sha.update(chunk)
                length += len(chunk)
            finished.append(length)
            return web.json_response({'size':length,'digest':sha.hexdigest()})

        from types import SimpleNamespace
        grants = module('web_grants')
        key = secrets.token_hex(32)
        for port in range(8180,8188):
            editor = SimpleNamespace(sockets={})
            app,auth = application(users,key,port,signer,editor)
            grants.install_web_grants(app,editor,port,lambda uid:False)
            auth.access_control.api_identity = contextvars.ContextVar('identity')
            auth.api_guard = api_guard(store,auth.users_db,auth.access_control)
            app.router.add_get('/media',media)
            app.router.add_get('/relay',relay)
            app.router.add_post('/upload/test',receive)
            app.router.add_get('/binary',binary)
            await serve(app,port)
        args = (tmp_path/'scheduler.sqlite3',users)
        await serve(create_app(Config(*args,tmp_path/'monitor.db',public_origin=cfg.origin(8191)),background=False),8191)
        console = Config(*args,tmp_path/'console.db',port=8444,tls_cert='test',tls_key='test')
        console_app = admin_app(console,AESGCM(secrets.token_bytes(32)))
        await serve(console_app,8444,tls)
        await serve(gateway_app(store,'127.0.0.1:8443'),8443,tls)
        proc = subprocess.Popen(cmd+['-g','daemon off;'])
        stack.callback(proc.wait,5)
        stack.callback(proc.terminate)
        await asyncio.sleep(.3)
        assert proc.poll() is None
        from tools.deploy_https_proxy import readiness
        from cryptography import x509
        serial = x509.load_pem_x509_certificate(pem).serial_number
        for role in cfg.networks:
            source = ('127.0.0.3' if role == 'management' else '127.0.0.1',0)
            checks = await asyncio.to_thread(readiness,cfg,role,trusted,serial,source)
            assert checks and all(code == 200 for _,_,code in checks), checks
        client = await stack.enter_async_context(ClientSession(cookie_jar=CookieJar(unsafe=True),connector=TCPConnector(ssl=trusted)))
        for port in range(8180,8188):
            assert (await client.get(f'http://127.0.0.1:{port}/am/ready')).status == 200
            assert (await client.get(f'http://127.0.0.1:{port}/login')).status == 403
        management = await stack.enter_async_context(ClientSession(
            connector=TCPConnector(ssl=trusted,local_addr=('127.0.0.3',0))))
        assert (await client.get(cfg.origin(8191)+'/login')).status == 403
        assert (await client.get(console.origin+'/login')).status == 403
        assert (await management.get(console.origin+'/login')).status == 200
        assert (await management.get(cfg.origin(8191)+'/login')).status == 200
        assert (await management.get(cfg.origin(8191)+'/api/jobs')).status == 401
        assert (await management.get('https://127.0.0.1:8443/healthz')).status == 403
        for port in range(8180,8184):
            origin = cfg.origin(port)
            assert (await client.get(origin+'/login?private=sample')).status == 200
        origin = cfg.origin(8180)
        async def login(**data):
            r = await client.post(origin+'/login',data=dict(username='alice',**data),headers={'Origin':origin})
            assert r.status in (200,202), r.status
            return await r.json()
        first = await login(password=password)
        binding = await login(challenge=first['challenge'],code=invite)
        otp = pyotp.TOTP(binding['secret'])
        assert (await login(challenge=binding['challenge'],code=otp.at(time.time()-30),remember="1"))['authenticated']
        info = await (await client.get(origin+'/am/instance')).json()
        assert info['port'] == 8180 and info['application'] == cfg.application(8180)
        assert (await client.get(cfg.origin(8181)+'/api/jobs')).status == 401
        assert (await client.get('https://127.0.0.1:8444/apply/8184')).status == 404
        status = await client.get(info['application']+'/request')
        assert status.status == 200 and (await status.json())['read_only']
        submission = await client.post(info['application']+'/request',headers={'Origin':console.origin},json={'action':'apply','otp':otp.now()})
        assert submission.status == 403 and (await submission.json())['error'] == 'issuance_disabled'
        # Issue a synthetic, short-lived grant in the test fixture only.
        from monitor.security import applications
        from monitor.security.vault import reveal
        from monitor.portal import STAFF_SCOPES
        from monitor.api import STATE
        vault = console_app[STATE].vault
        with store.db(True) as db:
            session = db.execute('SELECT id FROM sessions WHERE uid=?',('u',)).fetchone()[0]
        ctx = dict(secure=True, gateway_application=True, ip=cfg.host, port=8180, peer=cfg.host)
        reservation = applications.process(store,'u',session,ctx,'',dict(action='apply',otp=otp.now(),label='test',scopes=STAFF_SCOPES))
        with store.db(True) as db:
            result = applications.decide(store,db,'u',dict(action='api_approve_request',id=reservation['id'],
                                         scopes=STAFF_SCOPES,expires=int(time.time())+3600),vault=vault)
            headers = {'Authorization':'Bearer '+reveal(db,vault,'u',result['key_id'])}
        assert (await client.get('https://127.0.0.1:8443/api/jobs',headers=headers)).status == 200
        from monitor.security.api_keys import manage
        with store.db(True) as db:
            manage(store,db,'u',dict(action='api_revoke',id=result['key_id']))
        assert (await client.get('https://127.0.0.1:8443/api/jobs',headers=headers)).status in (401,403)
        page = await client.get(origin+'/')
        assert page.status == 200
        cookie = page.cookies['am_editor_8180']
        assert cookie['secure'] and cookie['httponly'] and cookie['samesite'] == 'Strict'
        async with client.ws_connect(origin+'/ws',origin=origin) as editor_ws:
            assert await editor_ws.receive_str(timeout=5) == 'ready'
            grant = await client.post(origin+'/am/uploads/authorize',headers={
                'Origin':origin,'X-AM-Client':'test','X-AM-Method':'POST','X-AM-Path':'/prompt'})
            assert grant.status == 200
            ticket = (await grant.json())['ticket']
            submit = {'Origin':origin,'X-AM-Web-Grant':ticket}
            # Synthetic echo handler, no workflow execution or outbound request.
            assert (await client.post(origin+'/prompt',headers=submit,json={})).status == 200
            assert (await client.post(origin+'/prompt',headers=submit,json={})).status == 403
        history = await client.get(origin+'/relay')
        assert history.status == 200 and (await history.json())['user'] == 'u'
        await uploads(client,origin,cfg.upload,finished)
        data = secrets.token_bytes(65536)
        (tmp_path/'sample.bin').write_bytes(data)
        response = await client.get(origin+'/media',headers={'Range':'bytes=1024-2047'})
        assert response.status == 206 and await response.read() == data[1024:2048]
        assert response.headers['Content-Range'] == 'bytes 1024-2047/65536'
        response = await client.get(origin+'/media',headers={'Range':'bytes=2048-', 'If-Range':response.headers['Last-Modified']})
        assert response.status == 206 and await response.read() == data[2048:]
        for _ in range(2):
            async with client.ws_connect(origin+'/binary',origin=origin) as ws:
                await ws.send_bytes(data)
                assert await ws.receive_bytes(timeout=5) == data
        sockets = []
        for port in range(8180,8184):
            origin = cfg.origin(port)
            if port != 8180:
                assert (await login(password=password))['authenticated']
            info = await (await client.get(origin+'/am/instance')).json()
            assert info['port'] == port and info['application'] == cfg.application(port)
            sockets.append(await stack.enter_async_context(client.ws_connect(origin+'/binary',origin=origin,heartbeat=10)))
        duration = int(os.getenv('AM_SOAK_SECONDS') or 0)
        deadline = time.monotonic()+duration
        async def observe(ws):
            while True:
                await ws.send_bytes(data)
                assert await ws.receive_bytes(timeout=10) == data
                if time.monotonic() >= deadline:
                    return
                await asyncio.sleep(5)
        await asyncio.gather(*(observe(ws) for ws in sockets))
        log = (tmp_path/'access.log').read_text()
        assert log and 'private' not in log and 'sample' not in log


async def uploads(client, origin, mib, finished):
    # Same generated bytes for every pass, bounded working set and no production media.
    block = secrets.token_bytes(1024*1024)
    expected = hashlib.sha256()
    for _ in range(mib):
        expected.update(block)
    async def stream():
        for _ in range(mib):
            yield block
    speeds = []
    for _ in range(3):
        started = time.monotonic()
        async with client.post(origin+'/upload/test',data=stream(),headers={'Origin':origin}) as response:
            assert response.status == 200
            assert await response.json() == {'size':mib*len(block),'digest':expected.hexdigest()}
        speeds.append(round(mib/(time.monotonic()-started),2))
    assert finished == [mib*len(block)]*3
    async with client.post(origin+'/upload/test',data=b'',headers={
            'Content-Length':str((mib+2)*len(block)+1),'Origin':origin},expect100=True) as response:
        assert response.status == 413
    assert len(finished) == 3
    print('HTTPS upload MiB/s',speeds,'median',statistics.median(speeds))


@pytest.mark.asyncio
async def test_passkey_ingress(tmp_path,monkeypatch):
    from monitor.ingress import current
    from monitor.security.enrollment import listing
    users, password, store, _ = prepare(tmp_path)
    import pyotp
    entries = json.loads(users.read_text())
    entries['reviewer'] = dict(username='reviewer',admin=True,password=entries['u']['password'])
    users.write_text(json.dumps(entries))
    tls,_,server_pem,_ = tls_pair(tmp_path)
    roots = []
    clients = []
    for directory in ('registered','unlisted'):
        path = tmp_path/directory
        path.mkdir()
        _,client,pem,fp = tls_pair(path,directory)
        client.load_verify_locations(cadata=server_pem.decode())
        roots.append(pem)
        clients.append((client,fp))
    from cryptography.hazmat.primitives import serialization as ser
    from test_device_registration import device, issuer
    device_ca, signing_key = issuer()
    roots.append(device_ca.public_bytes(ser.Encoding.PEM))
    (tmp_path/'device-ca.crt').write_bytes(b''.join(roots))
    secret = secrets.token_urlsafe(48)
    (tmp_path/'device-proxy.conf').write_text(f'proxy_set_header X-AM-Device-Proxy "{secret}";')
    settings = json.loads((ROOT/'deploy/220/ingress.example.json').read_text())
    settings.update(staff=['127.0.0.1/32'],management=['127.0.0.3/32'],passkey_devices={clients[0][1]:'WIN-01'},device_registration=True,
                    device_proxy_sha256=hashlib.sha256(secret.encode()).hexdigest())
    config = tmp_path/'ingress.json'
    config.write_text(json.dumps(settings))
    cfg = load(config)
    monkeypatch.setenv('AM_INGRESS',str(config))
    current.cache_clear()
    text = render(cfg).replace('/etc/comfy-https/','').replace('server.crt','pair.pem').replace('server.key','pair.pem')
    text = text.replace('/run/comfy-ingress.pid','nginx.pid').replace('/var/log/nginx/comfy-ingress.log','access.log')
    temps = ''.join(f'{kind}_temp_path {kind};\n' for kind in ('proxy','client_body','uwsgi','fastcgi','scgi'))
    site = tmp_path/'nginx.conf'
    ip_origin = None
    if os.environ.get('AM_TEST_IP'):
        # The autouse fixture guarantees a loopback-only namespace. Mirror the
        # first employee listener on an address assigned only to that namespace.
        from ipaddress import IPv4Address
        from pathlib import Path
        from monitor.isolated_tls import validate_tls
        ip = str(IPv4Address(os.environ['AM_TEST_IP']))
        ip_origin = 'https://'+ip
        keys = Path(os.environ['AM_TEST_TLS'])
        validate_tls(keys, ip)
        first = text.split('server {', 1)[1].split('server {', 1)[0]
        first = first.replace('127.0.0.1:9180',ip+':443').replace('localhost:9180',ip)
        first = first.replace('server_name localhost;', 'server_name '+ip+';')
        first = first.replace('ssl_certificate pair.pem;', 'ssl_certificate '+str(keys/'server.crt')+';')
        first = first.replace('ssl_certificate_key pair.pem;', 'ssl_certificate_key '+str(keys/'server.key')+';')
        text = text.rstrip()[:-1]+'server {'+first+'}\n'
    site.write_text(text.replace('http {','http {\n'+temps))
    cmd = [os.getenv('AM_NGINX','nginx'),'-e','stderr','-p',str(tmp_path)+'/', '-c',str(site)]
    async with AsyncExitStack() as stack:
        stack.callback(current.cache_clear)
        console = Config(tmp_path/'scheduler.sqlite3',users,tmp_path/'console.db',port=8444,tls_cert='test',tls_key='test')
        manager = TestServer(admin_app(console,AESGCM(secrets.token_bytes(32))),host=cfg.host,port=8444)
        await manager.start_server(ssl=tls)
        stack.push_async_callback(manager.close)
        for port in range(8180,8184):
            app,_ = application(users,secrets.token_hex(32),port)
            server = TestServer(app,host=cfg.host,port=port)
            await server.start_server()
            stack.push_async_callback(server.close)
        proc = subprocess.Popen(cmd+['-g','daemon off;'])
        stack.callback(proc.wait,5)
        stack.callback(proc.terminate)
        await asyncio.sleep(.3)
        assert proc.poll() is None
        async def session(context):
            return await stack.enter_async_context(ClientSession(connector=TCPConnector(ssl=context)))
        no_cert = await session(ssl.create_default_context(cadata=server_pem.decode()))
        unknown = await session(clients[1][0])
        approved = await session(clients[0][0])
        from cryptography import x509
        from tools.deploy_https_proxy import readiness
        serial = x509.load_pem_x509_certificate(server_pem).serial_number
        checks = await asyncio.to_thread(readiness,cfg,'staff',clients[0][0],serial)
        assert len(checks) == 4 and all(code==200 for _,_,code in checks)
        assert (await no_cert.get(console.origin+'/apply/8180')).status == 404
        for port in range(8180,8184):
            origin = cfg.origin(port)
            assert (await no_cert.get(origin+'/login')).status == 400
            assert (await unknown.get(origin+'/login')).status == 403
            assert 'data-passkey' in await (await approved.get(origin+'/login')).text()
            assert (await approved.post(origin+'/login',data=dict(username='alice',password=password))).status == 403
            url = origin+'/am/passkey'
            body = dict(action='apply',username='new_user',employee='Test Employee')
            assert (await approved.post(url,json=body)).status == 400
            assert (await approved.post(url,json=body,headers={'Origin':origin})).status == 200
            assert (await (await approved.get(url)).json())['state'] == 'pending'
        assert len(listing(store)) == 1
        trusted = ssl.create_default_context(cadata=server_pem.decode())
        review = await stack.enter_async_context(ClientSession(cookie_jar=CookieJar(unsafe=True),
            connector=TCPConnector(ssl=trusted,local_addr=('127.0.0.3',0))))
        headers = {'Origin':console.origin}
        async def post(path,**data):
            return await review.post(console.origin+'/api/'+path,headers=headers,json=data)
        login = await post('login',username='reviewer',password=password)
        factor = await login.json()
        assert factor['stage'] == 'bind'
        otp = pyotp.TOTP(factor['secret'])
        assert (await post('login',username='reviewer',challenge=factor['challenge'],code=otp.now())).status == 200
        info = await (await review.get(console.origin+'/api/security')).json()
        rid = info['enrollments'][0]['id']
        assert (await post('security',action='passkey_approve',id=rid)).status == 403
        assert (await post('security',action='passkey_approve',id=rid,otp=otp.at(time.time()+30))).status == 200
        assert (await (await approved.get(url)).json())['state'] == 'approved'
        options = await approved.post(url,json=dict(action='begin',purpose='register'),headers={'Origin':origin})
        assert (await options.json())['options']['rp']['id'] == 'localhost'
        # A second PC starts without a client certificate. Administrator approval is
        # the only action needed before the issuer can deliver a usable certificate.
        from monitor.device_issuer import application as registration_app
        from monitor.security import mfa
        from types import SimpleNamespace
        issuer_server = TestServer(registration_app(cfg, users, device_ca, signing_key), host=cfg.host)
        await issuer_server.start_server(ssl=tls)
        stack.push_async_callback(issuer_server.close)
        device_key, payload = device()
        async def register(route):
            r = await no_cert.post(issuer_server.make_url('/'+route),json=payload)
            assert r.status == 200
            return await r.json()
        req = await register('request')
        assert (await register('poll'))['state'] == 'pending'
        offset = 60
        monkeypatch.setattr(mfa,'time',SimpleNamespace(time=lambda:time.time()+offset))
        async def approve(action):
            return await post('security',action=action,id=req['id'],otp=otp.at(time.time()+offset))
        assert (await approve('passkey_approve')).status == 200
        leaf = (await register('poll'))['certificate']
        pair = tmp_path/'issued.pem'
        pair.write_bytes(leaf.encode()+device_key.private_bytes(ser.Encoding.PEM,ser.PrivateFormat.PKCS8,ser.NoEncryption()))
        managed = ssl.create_default_context(cadata=server_pem.decode())
        managed.load_cert_chain(pair)
        browser = await session(managed)
        for port in range(8180,8184):
            origin = cfg.origin(port)
            url = origin+'/am/passkey'
            assert (await (await browser.get(url)).json())['asset'] == req['asset']
        if ip_origin:
            original = current().origin
            monkeypatch.setattr(current(), 'origin',lambda p: ip_origin if int(p)==8180 else original(p))
            origin, url = ip_origin, ip_origin+'/am/passkey'
            async def ip_session(with_device):
                trust = ssl.create_default_context(cafile=keys/'ca.crt')
                if with_device:
                    trust.load_cert_chain(pair)
                return await stack.enter_async_context(ClientSession(cookie_jar=CookieJar(unsafe=True),
                    connector=TCPConnector(ssl=trust,local_addr=('127.0.0.1',0))))
            guest, browser = await ip_session(False), await ip_session(True)
            assert (await guest.get(origin+'/login')).status == 400
            assert (await browser.get(origin+'/login')).status == 200
            assert (await (await browser.get(url)).json())['asset'] == req['asset']
        async def employee(action, **data):
            return await browser.post(url, json=dict(action=action,**data), headers={'Origin':origin})
        assert (await employee('begin',purpose='register')).status == 400
        factor = await (await employee('device')).json()
        assert factor['stage'] == 'bind'
        code = pyotp.TOTP(factor['secret']).at(time.time()+offset)
        assert (await employee('mfa',challenge=factor['challenge'],code=code)).status == 200
        assert (await browser.get(origin+'/')).status == 200
        async with browser.ws_connect(origin.replace('https://','wss://')+'/ws',origin=origin) as ws:
            assert not ws.closed
        offset += 30
        assert (await approve('passkey_reset')).status == 200
        assert (await browser.get(origin+'/')).status == 403
        assert (await register('poll'))['state'] == 'reset'
        assert secret not in (tmp_path/'access.log').read_text()


def test_external_rotation(tmp_path):
    """No CA key on the listener. Verify the IP chain and reload a temporary nginx only."""
    import signal
    from tools.https_220 import rotate, probe, inspect_leaf
    from monitor.isolated_tls import validate_tls
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from datetime import datetime, timedelta, timezone
    from ipaddress import ip_address

    cfg = load(ROOT/'deploy/220/ingress.example.json')
    ca_key = ec.generate_private_key(ec.SECP256R1())
    server_key = ec.generate_private_key(ec.SECP256R1())
    ca = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME,'Temporary test root')])
    now = datetime.now(timezone.utc)
    pem = serialization.Encoding.PEM
    def issue(key, days, root=False):
        name = ca if root else x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME,'test.invalid')])
        builder = (x509.CertificateBuilder().subject_name(name).issuer_name(ca).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5))
                   .not_valid_after(now+timedelta(days=days))
                   .add_extension(x509.BasicConstraints(ca=root,path_length=None),True))
        if not root:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address(cfg.host))]),False)
        return builder.sign(ca_key,hashes.SHA256()).public_bytes(pem)

    (tmp_path/'ca.crt').write_bytes(issue(ca_key,90,True))
    leaf = tmp_path/'server.crt'
    leaf.write_bytes(issue(server_key,2))
    key = tmp_path/'server.key'
    key.write_bytes(server_key.private_bytes(pem,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    key.chmod(0o600)
    validate_tls(tmp_path,cfg.host)
    with pytest.raises(subprocess.CalledProcessError):
        validate_tls(tmp_path,'192.0.2.1')
    candidate = tmp_path/'replacement.crt'
    candidate.write_bytes(issue(server_key,60))
    config = tmp_path/'nginx.conf'
    config.write_text('pid nginx.pid; error_log stderr; events {} http { access_log off; '
                      'client_body_temp_path body; proxy_temp_path proxy; fastcgi_temp_path fastcgi; '
                      'scgi_temp_path scgi; uwsgi_temp_path uwsgi; server { listen 127.0.0.1:9180 ssl; '
                      'ssl_certificate server.crt; ssl_certificate_key server.key; return 204; } }')
    cmd = [os.getenv('AM_NGINX','nginx'),'-e','stderr','-p',str(tmp_path)+'/', '-c',str(config)]
    proc = subprocess.Popen(cmd+['-g','daemon off;'])
    def verify(serial):
        for _ in range(50):
            assert proc.poll() is None
            try:
                if probe(cfg.host,9180,tmp_path) == serial:
                    return
            except ConnectionRefusedError:
                pass
            time.sleep(.05)
        raise AssertionError('test certificate did not become active')
    def activate(serial):
        subprocess.run(cmd+['-t'],check=True)
        proc.send_signal(signal.SIGHUP)
        verify(serial)
    try:
        verify(inspect_leaf(leaf).serial_number)
        assert rotate(cfg,tmp_path,candidate,activate)
        current = leaf.read_bytes()
        candidate.write_bytes(issue(server_key,61))
        def fail(serial):
            activate(serial)
            if serial == inspect_leaf(candidate).serial_number:
                raise RuntimeError('simulated validation failure')
        with pytest.raises(RuntimeError,match='simulated validation failure'):
            rotate(cfg,tmp_path,candidate,fail)
        assert leaf.read_bytes() == current
        verify(inspect_leaf(leaf).serial_number)
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_managed_process_identity(tmp_path):
    """Only a test child launched inside this network namespace may be signalled."""
    import shutil
    import sys
    script = tmp_path/'tools'/'managed_worker.py'
    script.parent.mkdir()
    shutil.copyfile(ROOT/'tools'/script.name,script)
    (tmp_path/'main.py').write_text('''import socket,time
from pathlib import Path
with socket.socket() as s:
    s.bind(('127.0.0.1',8187))
    s.listen()
    Path('ready').touch()
    time.sleep(30)
''')
    # A Conda build may omit pidfd_open. Exercise the same pidfd-based checks
    # with an explicitly selected system interpreter, keeping the worker on Conda.
    cmd = [os.environ.get('AM_TEST_CONTROL_PYTHON', sys.executable),str(script)]
    process = subprocess.Popen(cmd+['launch',sys.executable,'main.py','--listen','127.0.0.1','--port','8187'],
                               cwd=tmp_path,env=dict(os.environ,ACCOUNT_MANAGER_INSTANCE_PORT='8187'))
    try:
        for _ in range(50):
            if (tmp_path/'ready').exists():
                break
            time.sleep(.05)
        assert process.poll() is None and (tmp_path/'ready').exists()
        params = ['8187','127.0.0.1',str(tmp_path)]
        subprocess.run(cmd+['check']+params,check=True)
        record = tmp_path/'logs/instances/8187/worker.json'
        saved = json.loads(record.read_text())
        assert saved[0] == process.pid
        record.write_text(json.dumps([process.pid,'0',saved[2]]))
        rejected = subprocess.run(cmd+['stop']+params,capture_output=True)
        assert rejected.returncode and b'identity or listener mismatch' in rejected.stderr
        assert process.poll() is None
        record.write_text(json.dumps(saved))
        subprocess.run(cmd+['stop']+params,check=True)
        assert process.wait(timeout=3) == -15
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=3)
