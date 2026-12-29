import datetime as dt
import json
import secrets
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa, ec

from monitor.device_issuer import application
from monitor.ingress import Ingress
from monitor.security import Denied, enrollment
from monitor.security.device_registration import request_device, collect
from test_api_keys import tls_pair
from test_passkey import lab


def issuer():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'Lab device issuer')])
    now = dt.datetime.now(dt.timezone.utc)
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
          .serial_number(x509.random_serial_number()).not_valid_before(now-dt.timedelta(minutes=1))
          .not_valid_after(now+dt.timedelta(days=180)).add_extension(x509.BasicConstraints(True, 0), True)
          .add_extension(x509.KeyUsage(False,False,False,False,False,True,True,False,False), True)
          .sign(key, hashes.SHA256()))
    return ca, key


def device():
    key = rsa.generate_private_key(65537, 2048)
    csr = (x509.CertificateSigningRequestBuilder().subject_name(x509.Name([]))
           .add_extension(x509.BasicConstraints(True, None), True).sign(key, hashes.SHA256()))
    return key, dict(token=secrets.token_hex(32), platform='Windows', host='LAB', version='11',
                     csr=csr.public_bytes(serialization.Encoding.PEM).decode(), username='staff_one', employee='林晓')


def test_approval(tmp_path):
    store, users, ctx = lab(tmp_path)
    ca, signer = issuer()
    key, data = device()
    for invalid in (dict(platform='Linux'),dict(csr='bad'),dict(username='alice')):
        with pytest.raises(Denied):
            request_device(store, users.load_users(), ctx, dict(data, **invalid))
    req = request_device(store, users.load_users(), ctx, data)
    assert req == request_device(store, users.load_users(), ctx, data)
    with pytest.raises(Denied, match='request_changed'):
        request_device(store, users.load_users(), ctx, dict(data, host='OTHER'))
    assert collect(store, ctx, data, ca, signer) == {'state':'pending'}
    with pytest.raises(Denied):
        collect(store, ctx, device()[1], ca, signer)
    with store.db(True) as db:
        with pytest.raises(Denied):
            enrollment.decide(store, db, ctx, 'admin', req['id'], 'passkey_approve')
        ctx.update(device_registration=True)
        enrollment.decide(store, db, ctx, 'admin', req['id'], 'passkey_approve')
    response = collect(store, ctx, data, ca, signer)
    assert response == collect(store, ctx, data, ca, signer)
    cert = x509.load_pem_x509_certificate(response['certificate'].encode())
    cert.verify_directly_issued_by(ca)
    assert cert.public_key() == key.public_key()
    assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert list(cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value) == [x509.ExtendedKeyUsageOID.CLIENT_AUTH]
    with store.db(True) as db:
        enrollment.decide(store, db, ctx, 'admin', req['id'], 'passkey_reject')
    assert collect(store, ctx, data, ca, signer) == {'state':'rejected'}
    assert not users.get_user('staff_one')[0]


@pytest.mark.parametrize('platform', ['macOS', 'Windows'])
def test_employee_binding_window_starts_at_approval(tmp_path, monkeypatch, platform):
    store, users, ctx = lab(tmp_path)
    ctx.update(device_registration=True)
    ca, signer = issuer()
    now = time.time()
    monkeypatch.setattr(enrollment, 'time', SimpleNamespace(time=lambda: now))
    body = dict(device()[1], platform=platform)
    req = request_device(store, users.load_users(), ctx, body)
    assert enrollment.listing(store)[0]['until'] == now + 86400
    now += 1800
    with store.db(True) as db:
        enrollment.decide(store, db, ctx, 'admin', req['id'], 'passkey_approve')
    deadline = now + 12 * 3600
    assert enrollment.listing(store)[0]['until'] == deadline
    now += 601
    assert collect(store, ctx, body, ca, signer)['state'] == 'approved'
    now = deadline - 1
    with store.db() as db:
        cert = db.execute('SELECT cert FROM enrollments WHERE id=?', (req['id'],)).fetchone()[0]
        assert enrollment.issued(db, cert)['until'] == deadline
    now = deadline
    with store.db() as db, pytest.raises(Denied, match='device_unapproved'):
        enrollment.issued(db, cert)
    assert enrollment.listing(store)[0]['state'] == 'expired'
    assert collect(store, ctx, body, ca, signer) == {'state': 'expired'}
    new = request_device(store, users.load_users(), ctx, dict(device()[1], platform=platform))
    assert new['id'] != req['id'] and new['asset'] != req['asset']


def test_disable_requires_otp_and_does_not_restore_previous_certificate(tmp_path, monkeypatch):
    from monitor.security.admin import action
    store, users, ctx = lab(tmp_path)
    ctx.update(device_registration=True)
    ca, signer = issuer()
    _, data = device()
    req = request_device(store, users.load_users(), ctx, data)
    with store.db(True) as db:
        enrollment.decide(store, db, ctx, 'admin', req['id'], 'passkey_approve')
    collect(store, ctx, data, ca, signer)
    with store.db(True) as db:
        uid, cert = db.execute('SELECT uid,cert FROM enrollments').fetchone()
        db.execute("UPDATE enrollments SET state='active',until=NULL")
        db.execute("INSERT INTO sessions(id,uid,admin,until) VALUES('sid','admin',1,?)",(time.time()+300,))
        assert enrollment.issued(db, cert)['asset'] == req['asset']
    accounts = {uid:dict(username='staff_one',admin=False)}
    def disable(value, version):
        return action(store, accounts, ctx, 'admin', 'sid', dict(action='policy',uid=uid,
            changes=dict(disabled=value),version=version))
    assert disable(True, 0)['status'] == 403
    monkeypatch.setattr(store, 'verify', lambda *args: True)
    assert disable(True, 0)['ok'] and disable(False, 1)['ok']
    with store.db() as db, pytest.raises(Denied):
        enrollment.issued(db, cert)
    assert collect(store, ctx, data, ca, signer)['state'] == 'reset'


@pytest.mark.asyncio
async def test_tls(tmp_path):
    store, users, ctx = lab(tmp_path)
    base = json.loads((Path(__file__).parents[1]/'deploy/220/ingress.example.json').read_text())
    cfg = Ingress(dict(base, staff=['127.0.0.1/32'], passkey_devices={}, device_registration=True,
                       device_proxy_sha256='a'*64))
    server, client, _, _ = tls_pair(tmp_path)
    app = application(cfg, users.database, *issuer())
    service = TestServer(app)
    await service.start_server(ssl=server)
    try:
        async with ClientSession() as session:
            data = dict(device()[1], platform='macOS')
            async def post(path, **kw):
                return await session.post(service.make_url(path), json=data, ssl=client, **kw)
            assert (await post('/request', headers={'Origin':'null'})).status == 403
            assert (await (await post('/request')).json())['asset'].startswith('MAC-')
            assert (await (await post('/poll')).json())['state'] == 'pending'
            assert enrollment.listing(store)[0]['host'] == 'LAB'
    finally:
        await service.close()
