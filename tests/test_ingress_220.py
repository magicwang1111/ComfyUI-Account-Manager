import json
import pytest
from tools.deploy_https_proxy import ROOT, render, install
from monitor.ingress import Ingress, load

EXAMPLE = ROOT/'deploy/220/ingress.example.json'


def test_routes():
    cfg = load(EXAMPLE)
    text = render(cfg)
    assert text.count('deny all;') == 5 and 'allow ' not in text
    assert '8184' not in text and '8190' not in text
    for port in range(8180,8184):
        assert cfg.application(port) == f'https://172.16.4.220:8444/apply/{port}'
        assert f'listen 172.16.4.220:{port+1000} ssl;' in text
        assert f'proxy_pass http://127.0.0.1:{port};' in text
    assert cfg.application(8184) is None


@pytest.mark.parametrize('field,value', [('backend','0.0.0.0'),('proxy','127.0.0.1'),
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
