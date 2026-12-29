import json
import pytest
from tools.deploy_https_proxy import ROOT, render, install
from monitor.ingress import Ingress, load

EXAMPLE = ROOT/'deploy/220/ingress.example.json'


def test_device_profile(tmp_path):
    from hashlib import sha256
    from urllib.parse import quote
    from aiohttp.test_utils import make_mocked_request
    from monitor.security import Denied
    from monitor.security.source import approved_device
    from test_api_keys import tls_pair
    _, _, pem, fp = tls_pair(tmp_path)
    secret = 'x' * 48
    data = dict(json.loads(EXAMPLE.read_text()), passkey_devices={fp: 'WIN-001'},
                device_proxy_sha256=sha256(secret.encode()).hexdigest())
    cfg = Ingress(data)
    assert cfg.origin(8180) == 'https://localhost:9180'
    assert render(cfg).count('ssl_verify_client on;') == 4
    headers = {'X-AM-Device-Cert':quote(pem), 'X-AM-Device-Proxy':secret}
    req = make_mocked_request('GET','/login',headers=headers)
    assert approved_device(req,cfg) == fp
    with pytest.raises(Denied):
        approved_device(make_mocked_request('GET','/login'),cfg)
    cfg.devices.clear()
    with pytest.raises(Denied):
        approved_device(req,cfg)
    with pytest.raises(ValueError):
        Ingress(dict(data, host='192.0.2.1'))


def test_routes():
    cfg = load(EXAMPLE)
    text = render(cfg)
    assert text.count('deny all;') == 5 and 'allow ' not in text
    assert '8184' not in text and '8190' not in text
    for port in range(8180,8184):
        assert cfg.application(port) == f'https://127.0.0.1:8444/apply/{port}'
        assert f'listen 127.0.0.1:{port+1000} ssl;' in text
        assert f'proxy_pass http://127.0.0.1:{port};' in text
    assert cfg.application(8184) is None


@pytest.mark.parametrize('field,value', [('profile','production'),('host','172.16.4.220'),('host','0.0.0.0'),('backend','0.0.0.0'),('proxy','127.0.0.1'),
    ('staff',['::/0']),('management',['172.0.0.0/8']),('clients',['10.0.0.0/8']),('admin',9181)])
def test_invalid(field,value):
    with pytest.raises(ValueError):
        Ingress(dict(json.loads(EXAMPLE.read_text()), **{field:value}))


def test_install(tmp_path, monkeypatch):
    monkeypatch.setattr('tools.deploy_https_proxy.check_files',lambda p: None)
    monkeypatch.setattr('subprocess.run',lambda *a, **kw: None)
    site = tmp_path/'site.conf'
    install('first', 'apply', site)
    install('second', 'apply', site)
    install('second', 'apply', site)
    install('', 'rollback', site)
    assert site.read_text() == 'first'

@pytest.mark.parametrize('port', range(8180,8184))
def test_browser_context(tmp_path, monkeypatch, port):
    from aiohttp.test_utils import make_mocked_request
    from unittest.mock import Mock
    from monitor.security import Store, Denied
    cfg = load(EXAMPLE)
    cfg.networks['staff'] = ('192.0.2.0/24',)
    monkeypatch.setattr('monitor.ingress.current', lambda: cfg)
    store = Store(tmp_path/'users.json')
    store.initialize()
    transport = Mock()
    endpoints = {'peername':(cfg.proxy,12345), 'sockname':('127.0.0.1',port)}
    transport.get_extra_info.side_effect = lambda key,*a: endpoints.get(key)
    headers = {'Host':cfg.origin(port)[8:], 'Origin':cfg.origin(port), 'X-Forwarded-Proto':'https',
               'X-Forwarded-For':'192.0.2.7','X-Real-IP':'192.0.2.7'}
    def request(extra=None):
        return make_mocked_request('GET','/login',headers={**headers, **(extra or {})},transport=transport)
    req = request()
    ctx = store.context(req)
    assert (ctx['ip'],ctx['secure'],ctx['port']) == ('192.0.2.7', True,port)
    assert req['am_cookie'] == f'__Host-am_web_{port}'
    for change in ({'Host':'localhost'}, {'Origin':'http://'+headers['Host']}, {'X-Forwarded-Proto':'http'}):
        with pytest.raises(Denied):
            store.context(request(change))
    endpoints['peername'] = ('127.0.0.1',1234)
    with pytest.raises(Denied):
        store.context(request())


def test_renew_inactive(monkeypatch):
    from tools import https_220 as tls
    cfg = load(EXAMPLE)
    monkeypatch.setattr(tls.subprocess,'check_output',lambda *a,**k:'inactive')
    calls = []
    monkeypatch.setattr(tls.subprocess,'run',lambda cmd,**k:calls.append(cmd))
    tls.refresh(cfg,tls.active_services(cfg),123)
    assert not calls
    monkeypatch.setattr(tls.subprocess,'check_output',lambda cmd,**k:'inactive' if cmd[-1].endswith('admin') else 'active')
    ports = []
    monkeypatch.setattr(tls,'probe',lambda host,p:ports.append(p) or 123)
    tls.refresh(cfg,tls.active_services(cfg),123)
    assert calls[0][:2] == ['nginx','-t']
    assert calls[1:] == [['systemctl','reload','comfy-ingress'], ['systemctl','try-restart','comfy-https-gateway']]
    assert ports == [9180,9181,9182,9183,9191,8443]


def test_worker_preserves_only_signed_editor_audience(tmp_path):
    from aiohttp.test_utils import make_mocked_request
    from test_asset_routing import load as module
    signer = module('internal_api').InternalSigner(tmp_path/'test.secret')
    routes = module('distributed_routes').DistributedRoutes(None,signer,None,8180,60)
    request = make_mocked_request('GET','/api/assets',headers={
        'Cookie':'__Host-am_web_8180=one; __Host-am_web_8181=two; __Host-am_security=three; '
                 '__Host-editor-am_device_0123456789abcdef=four', 'If-Range':'test'})
    request['security'] = {'ip':'10.1.2.3'}
    request['am_cookie'] = '__Host-am_web_8180'
    headers = routes._forward_headers(request)
    assert 'one' in headers['Cookie'] and 'four' in headers['Cookie']
    assert 'two' not in headers['Cookie'] and 'three' not in headers['Cookie']
    assert headers['If-Range'] == 'test'
    assert signer.verify('SOURCE',headers['X-AM-Peer'],headers['X-AM-Audience'].encode(),
                         headers['X-AM-Peer-Time'],headers['X-AM-Peer-Proof'])


def test_expiry_uses_utc_for_both_certificate_interfaces():
    import datetime as dt
    from types import SimpleNamespace
    from tools.https_220 import expires_at

    expected = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc)
    legacy = SimpleNamespace(not_valid_after=expected.replace(tzinfo=None))
    modern = SimpleNamespace(not_valid_after_utc=expected)
    assert expires_at(legacy) == expires_at(modern) == expected


def test_rotation_recovery(tmp_path,monkeypatch):
    from tools import https_220 as tls
    from types import SimpleNamespace
    monkeypatch.setattr(tls,'check_files',lambda *p:None)
    monkeypatch.setattr(tls,'validate_tls',lambda *p:None)
    def leaf(path):
        value = int(path.read_text())
        return SimpleNamespace(serial_number=value,not_valid_after_utc=value)
    monkeypatch.setattr(tls,'inspect_leaf',leaf)
    current = tmp_path/'server.crt'
    candidate = tmp_path/'next.crt'
    current.write_text('1')
    candidate.write_text('2')
    seen = []
    def fail(serial):
        seen.append(serial)
        assert serial == int(current.read_text())
        if serial == 2:
            raise RuntimeError('test activation failure')
    cfg = load(EXAMPLE)
    with pytest.raises(RuntimeError,match='test activation failure'):
        tls.rotate(cfg,tmp_path,candidate,fail)
    assert seen == [2,1] and current.read_text() == '1'
    assert tls.rotate(cfg,tmp_path,candidate,seen.append)
    assert not tls.rotate(cfg,tmp_path,candidate,seen.append)
    assert seen == [2,1,2]
