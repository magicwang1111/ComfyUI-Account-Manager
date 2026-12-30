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


def sample(check):
    from scripts.evidence_114 import RULES
    if check=='mixed_version_resume':
        return dict(cases=[dict(creator=a,resumer=b,checkpoint=True,receipt=True,schema=True,canvas=True,
                                resume=dict(sample('cross_worker_resume'),job_sha256=str(i)*64))
                           for i,(a,b) in enumerate((('old','old'),('old','new'),('new','old'),('new','new')))])
    choices = dict(positive=1,port=8180,hash='a'*64,three=['a'*64,'b'*64,'c'*64])
    return {k:8181 if k=='resumed_worker' else choices.get(v,v) for k,v in RULES[check].items()}


@pytest.mark.parametrize('check',gate.REQUIRED)
def test_unstructured_or_missing_measurement_fails(check):
    results = sample(check)
    gate.evidence_114.measure(check,results,'old','new')
    results.pop(next(iter(results)))
    for invalid in (results,['case'],{'passed':True}):
        with pytest.raises(ValueError):
            gate.evidence_114.measure(check,invalid,'old','new')


def test_evidence_is_bound_to_snapshot_and_revision():
    old = dict(ref='old',routes=['GET /view'],nodes=gate.node_contract(contract()),registry={'Video':'Plugin'},
               http={key:'shape' for key in gate.HTTP},versions={'comfy':'version'})
    new = dict(old,ref='new',routes=[])
    artifacts, checks = {}, {}
    for check in gate.REQUIRED:
        item = dict(ref='new', check=check, passed=True, results=sample(check),target='isolated',paid_calls=0)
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
def test_disabled_whole_pool(monkeypatch, action):
    monkeypatch.setattr(sys,'argv',['stage','test-alias',action])
    monkeypatch.setattr(stage.subprocess,'run',lambda *a,**k:pytest.fail('disabled action'))
    with pytest.raises(SystemExit) as error:
        stage.main()
    assert error.value.code==2


def test_no_upload_before_gate(monkeypatch):
    action='rolling-update'
    monkeypatch.setattr(stage,'require_main',lambda rev:None)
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
    assert calls[-1][3:6]==['release-check','--ref','1'*40]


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


def test_production_exact_bytes_and_drift(monkeypatch):
    import hashlib
    def files(raw):
        return {'old.py':hashlib.sha256(raw).hexdigest()}
    raw = b'first\nlast\n'
    exact = files(b'first\nlast\r\n')
    monkeypatch.setattr(gate,'git',lambda *args:raw)
    monkeypatch.setattr(gate,'worker_files',lambda ref:files(raw))
    versions = dict(worker=exact,bootstrap='boot',shared=gate.runtime.fingerprint({'folder_paths_sha256':'f'}),
                    folder_paths_sha256='f')
    units = {str(port):str(port) for port in gate.runtime.PORTS}
    prod = dict(ref='old',normalized=files(raw),crlf_lines={'old.py':[2]},versions=versions,units=units)
    obs = dict(shared={'folder_paths_sha256':'f'},workers={port:dict(unit=port,bootstrap='boot',files=exact,
               normalized=files(raw),newer=[]) for port in units})
    assert gate.deployment('old',obs,prod)['passed']
    assert not gate.deployment('old',obs)['passed']
    for key,other in [('files',files(raw)),('unit','new'),('bootstrap','new'),('newer',['old.py'])]:
        with monkeypatch.context() as m:
            m.setitem(obs['workers']['8182'],key,other)
            assert not gate.deployment('old',obs,prod)['passed']
    for invalid in ([1],[2,2],[0],[True],'all',[]):
        with pytest.raises(ValueError):
            gate.production_files(dict(prod,crlf_lines={'old.py':invalid}),'old',files(raw))
    with pytest.raises(ValueError):
        gate.production_files(prod,'other',files(raw))
