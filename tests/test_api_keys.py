import contextvars
import datetime
import ipaddress
import secrets
import ssl
from urllib.parse import quote

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from monitor.security import Store, Denied
from monitor.security.admin import report, write_policy
from monitor.security.api_keys import manage
from monitor.security.http import api_guard
from test_security_http import application, prepare


def tls_pair(root, common_name='localhost'):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(minutes=1))
            .not_valid_after(now+datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1')), x509.DNSName('localhost')]), False)
            .sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    bundle = root / 'pair.pem'
    bundle.write_bytes(pem + key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.verify_mode = ssl.CERT_OPTIONAL
    client = ssl.create_default_context(cadata=pem.decode())
    for context in (server, client):
        context.load_cert_chain(bundle)
        context.load_verify_locations(cadata=pem.decode())
    return server, client, pem, cert.fingerprint(hashes.SHA256()).hex()


def setup(root):
    f, _, store, _ = prepare(root)
    server, client, pem, fingerprint = tls_pair(root)
    with store.db(True) as db:
        write_policy(db, '', dict(programmatic_api_enabled=True, allow=['127.0.0.0/8']))
        write_policy(db, 'u', dict(program=True, allow=['127.0.0.1']))
        device = manage(store, db, 'u', dict(action='api_device', label='pc', fingerprint=fingerprint))['id']
        params = dict(label='tool', device=device, ports=[8180, 8181], networks=['127.0.0.1'],
                      scopes=['jobs', 'submit', 'download', 'history', 'upload'])
        issued = manage(store, db, 'u', dict(action='api_create', **params))
    return f, store, server, client, pem, params, issued


def test_lifecycle(tmp_path):
    f, store, _, _, _, params, issued = setup(tmp_path)
    assert issued['secret'] not in str(report(store, {}))
    assert issued['secret'].encode() not in store.file.read_bytes()
    with Store(f).db(True) as db:
        for change in [dict(ports=[8179]), dict(networks=[]), dict(networks=['0.0.0.0/0']),
                       dict(scopes=['admin']), dict(expires=1)]:
            with pytest.raises(ValueError):
                manage(store, db, 'u', dict(params, action='api_create', **change))
        manage(store, db, 'u', dict(action='api_remove_device', id=params['device']))
        with pytest.raises(Denied):
            manage(store, db, 'u', dict(action='api_resume', id=issued['id']))
    assert report(store, {})['api_keys'][0]['state'] == 'revoked'


@pytest.mark.asyncio
async def test_live_tls(tmp_path, monkeypatch):
    f, store, server_tls, client_tls, pem, params, issued = setup(tmp_path)
    context = Store.context
    port = 8180

    def local(self, request):
        ctx = context(self, request)
        ctx['port'] = port  # TestServer listens on a random free port.
        return ctx

    monkeypatch.setattr(Store, 'context', local)
    app, auth = application(f, secrets.token_hex(32), port)
    auth.access_control.api_identity = contextvars.ContextVar('identity')
    auth.api_guard = api_guard(Store(f), auth.users_db, auth.access_control)
    server = TestServer(app, scheme='https')
    await server.start_server(ssl=server_tls)
    try:
        import asyncio
        from test_security_http import ROOT
        monkeypatch.syspath_prepend(str(ROOT / 'examples'))
        from comfy_api import Client
        ca = tmp_path / 'ca.pem'
        ca.write_bytes(pem)
        monkeypatch.setenv('NO_PROXY', '127.0.0.1')
        monkeypatch.setenv('COMFY_BASE', str(server.make_url('/')))
        monkeypatch.setenv('COMFY_CLIENT_CERT', str(ca))
        monkeypatch.setenv('COMFY_CLIENT_KEY', str(tmp_path / 'pair.pem'))
        monkeypatch.setenv('REQUESTS_CA_BUNDLE', str(ca))
        monkeypatch.setenv('COMFY_API_KEY', issued['secret'])
        assert await asyncio.to_thread(Client().jobs) == {'user': 'u'}
        async with ClientSession() as session:
            async def call(path='/api/jobs', tls=client_tls, method='GET'):
                async with session.request(method, server.make_url(path), ssl=tls,
                                           headers={'Authorization': 'Bearer ' + issued['secret']}) as r:
                    return r.status

            assert await call(tls=ssl.create_default_context(cadata=pem.decode())) == 403
            assert await call() == 200
            for path in ('/api/jobs/abc', '/view', '/history/abc', '/am/uploads/limits'):
                assert await call(path) == 200
            assert await call('/prompt', method='POST') == 403
            assert await call('/upload/image', method='POST') == 200
            assert await call('/am/api/prompt', method='POST') == 200
            port = 8182
            assert await call() == 403
            port = 8181
            assert await call() == 200
            with store.db(True) as db:
                write_policy(db, '', {'pause_api_submit': True})
                manage(store, db, 'u', dict(action='api_pause', id=issued['id']))
            assert await call() == 403
            with store.db(True) as db:
                manage(store, db, 'u', dict(action='api_resume', id=issued['id']))
                rotated = manage(store, db, 'u', dict(action='api_rotate', id=issued['id']))
            assert await call() == 401
            issued = rotated
            assert await call() == 200
            assert await call('/am/api/prompt', method='POST') == 403
            with store.db(True) as db:
                manage(store, db, 'u', dict(params, action='api_edit', id=issued['id'], scopes=['history']))
            assert await call() == 403
            assert await call('/history/abc') == 200
            with store.db(True) as db:
                manage(store, db, 'u', dict(action='api_revoke_all'))
            assert await call('/history/abc') == 401
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_admin_otp_and_query(tmp_path):
    import time
    from test_monitor_http import client_for, signin
    from monitor.security.admin import action
    from monitor.auth import read_accounts

    client, state, _, password = await client_for(tmp_path)
    try:
        assert (await signin(client, state, password)).status == 200
        store = state.security
        accounts = read_accounts(state.config.users)
        ctx = dict(ip='127.0.0.1', peer='127.0.0.1', port=8188, secure=True)
        sid = report(store, accounts)['sessions'][0]['id']
        params = dict(action='api_device', uid='b', label='office', fingerprint='1'*64)
        assert action(store, accounts, ctx, 'a', sid, params)['status'] == 403
        params['otp'] = state.test_otp.at(time.time()+30)
        result = action(store, accounts, ctx, 'a', sid, params)
        assert action(store, accounts, ctx, 'a', sid, params)['status'] == 403
        events = report(store, accounts, query=result['id'])['events']
        assert len(events) == 1 and events[0]['kind'] == 'admin_api_device'
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_verified_proxy(tmp_path, monkeypatch):
    f, store, _, _, pem, _, issued = setup(tmp_path)
    context = Store.context

    def local(self, request):
        ctx = context(self, request)
        ctx['port'] = 8180
        return ctx

    monkeypatch.setattr(Store, 'context', local)
    app, auth = application(f, secrets.token_hex(32), 8180)
    auth.access_control.api_identity = contextvars.ContextVar('identity')
    auth.api_guard = api_guard(store, auth.users_db, auth.access_control)
    server = TestServer(app)
    await server.start_server()
    try:
        with store.db(True) as db:
            write_policy(db, '', dict(strict_access=True, proxies=['127.0.0.1']))
        async with ClientSession() as session:
            headers = {'Authorization': 'Bearer ' + issued['secret'], 'X-Forwarded-Proto': 'https',
                       'X-Forwarded-For': '127.0.0.1', 'X-AM-Client-Verify': 'SUCCESS',
                       'X-AM-Client-Cert': quote(pem)}
            url = server.make_url('/api/jobs')
            assert (await session.get(url, headers=headers)).status == 403
            with store.db(True) as db:
                write_policy(db, '', dict(mtls_proxies=['127.0.0.1']))
            assert (await session.get(url, headers=headers)).status == 200
            for field, value in [('X-Forwarded-Proto', 'http'), ('X-AM-Client-Verify', 'NONE'),
                                 ('X-AM-Client-Cert', 'invalid'), ('X-Forwarded-For', '192.0.2.5')]:
                assert (await session.get(url, headers={**headers, field: value})).status == 403
    finally:
        await server.close()
