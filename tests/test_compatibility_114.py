import ast
import json
import subprocess
import sys

import pytest
from deploy import stage_114_pool as stage
from scripts import compatibility as gate


def contract():
    node = {'input':{'required':{'text':['STRING',{'default':'synthetic'}]},
                     'optional':{'mode':[['A','B'],{}]}},'output':['VIDEO','STRING']}
    return {'Video':node}


@pytest.mark.parametrize('change', ['registration','missing','required','default','options','order','output','type'])
def test_node_drift(change):
    info = contract()
    spec = info['Video']
    inputs = spec['input']
    if change == 'registration':
        info['New'] = info.pop('Video')
    elif change == 'missing':
        inputs['optional'].clear()
    elif change == 'required':
        inputs['required']['mode'] = inputs['optional'].pop('mode')
    elif change == 'default':
        inputs['required']['text'][1]['default'] = 'short'
    elif change == 'options':
        inputs['optional']['mode'][0].pop()
    elif change == 'order':
        spec['output'].reverse()
    elif change == 'output':
        spec['output'].pop()
    else:
        spec['output'][0] = 'IMAGE'
    old = dict(routes=[], nodes=gate.node_contract(contract()))
    assert 'synthetic' not in json.dumps(old)
    assert gate.differences(old, dict(old,nodes=gate.node_contract(info)))


def test_route_methods():
    assert gate.route(ast.parse("app.router.add_route('POST','/prompt', f)").body[0].value)=='POST /prompt'
    assert gate.route(ast.parse("routes.get('/view')").body[0].value)=='GET /view'
    assert gate.differences({'routes':['GET /view']},{'routes':['POST /view']})


def test_evidence_is_bound_to_snapshot_and_revision():
    old = dict(ref='old',routes=['GET /view'],nodes=gate.node_contract(contract()),registry={'Video':'Plugin'},
               http={key:'shape' for key in gate.HTTP},versions={'comfy':'version'})
    new = dict(old,ref='new',routes=[])
    artifacts, checks = {}, {}
    for check in gate.REQUIRED:
        item = dict(ref='new', check=check, passed=True, results=['case'],paid_calls=0)
        checks[check] = gate.digest(item)
        artifacts['evidence/'+gate.digest(item)+'.json'] = item
    approval = dict(baseline=gate.digest(old),candidate=gate.digest(new), reviewer='reviewer', rollback='old',
                    paid_calls=0, checks=checks, approved_changes={})
    def validate():
        return gate.validate_review(old,new,approval,artifacts.__getitem__)
    assert validate() == ['route removed GET /view']
    approval['approved_changes']['route removed GET /view'] = 'approved migration'
    assert not validate()
    approval['paid_calls'] = 1
    with pytest.raises(ValueError): validate()
    approval['paid_calls'] = 0
    next(iter(artifacts.values()))['ref'] = 'stale'
    with pytest.raises(ValueError): validate()
    artifacts.clear()
    with pytest.raises(KeyError): validate()


@pytest.mark.parametrize('action',['update','activate'])
def test_no_upload_before_gate(monkeypatch, action):
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if 'release-check' in cmd:
            raise subprocess.CalledProcessError(1,cmd)
        assert cmd[0] == 'git'
    monkeypatch.setattr(sys,'argv',['stage','test-alias',action])
    monkeypatch.setattr(stage.subprocess,'check_output',lambda *a,**k:'1'*40)
    monkeypatch.setattr(stage.subprocess,'run',run)
    monkeypatch.setattr(stage,'package',lambda *a,**k:pytest.fail('packaged despite rejection'))
    with pytest.raises(subprocess.CalledProcessError): stage.main()
    assert calls[-1][-3:]==['release-check','--ref','1'*40]


def test_runtime_snapshots_detect_removed_request_field(tmp_path,monkeypatch):
    monkeypatch.setattr(gate,'inventory',lambda ref: dict(ref=ref,routes=[]))
    path = tmp_path/'observations.json'
    probes = {key:dict(status=200,request=['prompt','front'],response=['result']) for key in gate.HTTP}
    raw = dict(ref='base', versions={'comfy':'v1'}, object_info=contract(), http=probes)
    path.write_text(json.dumps(raw))
    base = gate.snapshot('base',path)
    with pytest.raises(ValueError): gate.snapshot('other',path)
    probes['POST /prompt']['request'].remove('front')
    path.write_text(json.dumps(raw))
    assert gate.differences(base,gate.snapshot('base',path)) == ['http changed or missing POST /prompt']
    del probes['GET /ws']
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError): gate.snapshot('base',path)


def test_python_offline_guard():
    from scripts.offline_114 import guard
    guard('socket.connect',(None,('127.0.0.1',1234)))
    with pytest.raises(PermissionError): guard('socket.connect',(None,('192.0.2.1',443)))
    with pytest.raises(PermissionError): guard('subprocess.Popen',())
