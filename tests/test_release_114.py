from pathlib import Path
import sqlite3
from unittest.mock import Mock

import pytest

from deploy import rolling_114 as driver, roll_114 as roll, stage_114_pool as stage
from scripts import evidence_114 as evidence


def test_unit_mount_only():
    original = b'[Service]\nBindReadOnlyPaths=/core /opt/old:/pool /run/shared\n'
    updated = driver.binding(original,'/opt/old','/opt/new')
    assert updated == original.replace(b'/opt/old',b'/opt/new')
    for text in (original*2,original.replace(b'/pool',b'/pool-more'),original.replace(b'BindReadOnlyPaths',b'Other')):
        with pytest.raises(RuntimeError):
            driver.binding(text,'/opt/old','/opt/new')


@pytest.mark.parametrize('fault',['switch','start','probe','version','rollback','busy','ok'])
def test_single_instance_recovery(monkeypatch,tmp_path,fault):
    db = sqlite3.connect(':memory:')
    db.execute('create table scheduler_draining_workers(port primary key)')
    db.execute('create table receipts(id primary key)')
    db.execute('insert into receipts values(1)')
    db.commit()
    path = tmp_path/'unit'
    path.write_text('old')
    events = []
    def run(cmd,**kwargs):
        assert cmd[2]=='comfyui@8180'
        events.append(cmd[1])
        if fault=='start' and path.read_text()=='new' and cmd[1]=='start':
            raise RuntimeError('start failed')
    def switch(slot):
        assert slot==1
        path.write_text('new')
        if fault=='switch':
            raise RuntimeError('switch failed')
    def probe(slot):
        assert db.execute('select * from scheduler_draining_workers').fetchall()==[(8180,)]
        if fault in ('probe','rollback','busy') and path.read_text()=='new':
            raise RuntimeError('probe failed')
        return 42
    def verify(pid,reverting):
        assert pid==42
        assert path.read_text()==('old' if reverting else 'new')
        if (fault=='version' and not reverting) or fault=='rollback':
            raise RuntimeError('version mismatch')
    beat = Mock()
    monkeypatch.setattr(roll.sp,'run',run)
    monkeypatch.setattr(roll,'idle',lambda db,port: fault!='busy' or not events)
    monkeypatch.setattr(roll,'probe',probe)
    monkeypatch.setattr(roll,'heartbeat',beat)
    def execute():
        return roll.roll(db,8180,switch,rollback=lambda slot:path.write_text('old'),verify=verify)
    if fault=='ok':
        assert execute()
    else:
        with pytest.raises(RuntimeError):
            execute()
    assert bool(db.execute('select * from scheduler_draining_workers').fetchall())==(fault in ('rollback','busy'))
    assert path.read_text()==('new' if fault in ('ok','busy') else 'old')
    assert db.execute('select * from receipts').fetchall()==[(1,)]
    if fault!='busy':
        beat.assert_called_with(db,8180)
    if fault not in ('ok','busy'):
        assert events[-2:]==['stop','start']


def test_batch_stops_on_first_failure_and_rejects_drift(monkeypatch,tmp_path):
    db = sqlite3.connect(':memory:')
    db.execute('create table scheduler_draining_workers(port primary key)')
    before = dict(workers={str(p):dict(source='old',files={'a':'old'},bootstrap='x',newer=[]) for p in driver.live.PORTS}, shared={'folder_paths_sha256':'x'})
    plan = dict(previous={'a':'old'},worker={'a':'new'},bootstrap='x',folder_paths_sha256='x',
                shared=driver.live.fingerprint(before['shared']))
    monkeypatch.setattr(driver.live,'tree',lambda path:plan['worker'])
    monkeypatch.setattr(driver.live,'inventory',lambda:before)
    switched = Mock(side_effect=RuntimeError('rolled back'))
    monkeypatch.setattr(driver,'switch',switched)
    row = before['workers']['8187']
    row['newer']=['a']
    with pytest.raises(RuntimeError,match='since process start'):
        driver.batch(None,tmp_path,plan,db,tmp_path)
    switched.assert_not_called()
    row['newer']=[]
    with pytest.raises(RuntimeError,match='rolled back'):
        driver.batch(None,tmp_path,plan,db,tmp_path)
    assert switched.call_count==1 and switched.call_args.args[2]==8180


def test_worker_manifest_checks_transitive_imports():
    root=Path(__file__).parents[1]
    source={path:(root/path).read_text(encoding='utf8') for path in stage.FILES}
    assert 'provider_client.py' in stage.worker_manifest(source)
    assert 'deploy/provider_native.py' in stage.NATIVE
    source['deploy/provider_client.py']+='\nimport provider_missing\n'
    with pytest.raises(ValueError,match='provider_missing'):
        stage.worker_manifest(source)


@pytest.mark.parametrize('key,value',[('resumed_worker',8180),('accepted_orders',True),('deliveries',0),
                                      ('duplicate_charges',1),('duplicate_orders',False),('initial_worker_released',1)])
def test_resume_rejects_invalid_metrics(key,value):
    values = dict(evidence.RESUME,initial_worker=8180,resumed_worker=8183,queries=2,job_sha256='c'*64)
    values[key]=value
    with pytest.raises(ValueError):
        evidence.measure('cross_worker_resume',values,'old','new')


def test_evidence_collection_is_repeatable_and_rejects_incomplete_matrix(tmp_path):
    from test_compatibility_114 import sample
    from scripts import compatibility as gate
    import json
    dest = tmp_path/'review'
    for check in gate.REQUIRED:
        record = dict(ref='new',check=check,paid_calls=0,target='isolated',results=sample(check))
        path = tmp_path/(check+'.json')
        path.write_text(json.dumps(record))
    accepted = evidence.collect(tmp_path,dest,'old','new')
    assert len(accepted)==15 and accepted==evidence.collect(tmp_path,dest,'old','new')
    for digest in accepted.values():
        assert gate.digest(json.loads((dest/(digest+'.json')).read_bytes()))==digest
    path = tmp_path/'mixed_version_resume.json'
    record = json.loads(path.read_bytes())
    record['results']['cases'][0]['creator']='new'
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError,match='matrix'):
        evidence.collect(tmp_path,dest,'old','new')


def test_classify_reports_unregistered(monkeypatch):
    from scripts import compatibility as gate
    names = ['tests/test_'+n+'.py' for n in gate.FULL+gate.CANDIDATE]
    monkeypatch.setattr(gate,'git',lambda cmd,*args:b'[]' if cmd=='show' else '\n'.join(names).encode())
    gate.classify('new')
    names.append('tests/sub/test_new.py')
    with pytest.raises(ValueError,match='test_new.py'):
        gate.classify('new')


def test_deployment_checks_raw_and_normalized_versions(monkeypatch):
    from scripts import compatibility as gate
    monkeypatch.setattr(gate,'worker_files',lambda ref:{'a':'ok'})
    rows = {str(p):dict(files={'a':'ok'},normalized={'a':'ok'},bootstrap='same',newer=[])
            for p in driver.live.PORTS}
    data = dict(workers=rows,shared=dict(folder_paths_sha256='x'))
    assert gate.deployment('new',data)['passed']
    rows['8184']['newer']=['a']
    assert not gate.deployment('new',data)['passed']
    rows['8184'].update(newer=[],files={'a':'crlf'})
    result = gate.deployment('new',data)
    assert not result['passed'] and result['workers']['8184']['source_differences']==[]
    del rows['8184']
    with pytest.raises(ValueError):
        gate.deployment('new',data)


@pytest.mark.asyncio
async def test_trial_http_contract_and_privacy():
    from scripts import trial_114 as trial, compatibility as gate
    from aiohttp import web, ClientSession
    from aiohttp.test_utils import TestServer
    image, history = {}, {}
    async def handler(request):
        path = request.path
        if path=='/ws':
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_json(dict(type='status',data=dict(sid='private-id')))
            await ws.close()
            return ws
        if request.headers.get('other'):
            if path=='/api/view':
                raise web.HTTPForbidden()
            return web.json_response({})
        if path=='/api/upload/image':
            form = await request.post()
            image['png'] = form['image'].file.read()
            return web.json_response(dict(type='input',name='private-name',subfolder=''))
        if path=='/api/view':
            return web.Response(body=image['png'])
        if path=='/api/prompt':
            payload = await request.json()
            assert payload['partial_execution_targets']==['2'] and payload['number']==-5
            job = payload['prompt_id']
            history[job]=dict(status=dict(completed=True),outputs={'2':dict(images=['private-name'])})
            return web.json_response(dict(prompt_id=job,node_errors={}))
        if path=='/enqueue':
            return web.json_response(dict(job=(await request.json())['job']))
        if path.startswith('/api/history'):
            return web.json_response(history)
        if path.startswith('/am114/job/'):
            return web.json_response(dict(status='completed'))
        if path=='/api/queue':
            return web.json_response(dict(queue_pending=[],queue_running=[]))
        assert path=='/api/object_info'
        return web.json_response({k:dict(input={},output=[]) for k in ('EmptyImage','PreviewImage')})
    app = web.Application()
    app.router.add_route('*','/{tail:.*}',handler)
    async with TestServer(app) as server, ClientSession() as client, ClientSession(headers={'other':'1'}) as other:
        from unittest.mock import patch
        with patch.object(trial,'BASE',str(server.make_url('')).rstrip('/')):
            nodes,http = await trial.native(client,client,other,'synthetic')
    assert set(http)==gate.HTTP-{'POST /am/api/prompt','POST /upload/mask'}
    assert 'private-' not in str(http) and next(iter(history)) not in str(http)

@pytest.mark.parametrize('fail_at',[None,8182])
def test_real_unit_files_in_temporary_pool(tmp_path,monkeypatch,fail_at):
    import os
    if os.name!='posix':
        pytest.skip('Linux systemd unit file semantics')
    from deploy import install_114_pool as kit
    from types import SimpleNamespace
    old, new, backup = tmp_path/'old',tmp_path/'new',tmp_path/'backup'
    backup.mkdir()
    for folder in (old,new):
        (folder/'worker').mkdir(parents=True)
        (folder/'worker/module.py').write_text('version='+repr(folder.name))
    ports = list(driver.live.PORTS)
    pids = dict.fromkeys(ports,100)
    stopped = []
    def unit(port):
        return tmp_path/f'comfyui@{port}.service'
    for port in ports:
        unit(port).write_text(kit.worker_unit(old,port,False,1,2))
    # Exercise real atomic writes as an unprivileged user. Fake only the systemd, proc and service boundary.
    original_stat = Path.stat
    def stat(path,*args,**kwargs):
        data = original_stat(path,*args,**kwargs)
        if path.parent==tmp_path and path.suffix=='.service':
            return os.stat_result((*data[:4],0,*data[5:]))
        return data
    monkeypatch.setattr(Path,'stat',stat)
    def state(port):
        path = unit(port)
        target = new if str(new/'worker')+':/pool' in path.read_text() else old
        return dict(source=str(target/'worker'),files=driver.live.tree(target/'worker'),
                    bootstrap='same',newer=[],pid=pids[port],unit=driver.live.sha(path))
    shared = dict(folder_paths_sha256='x')
    def inventory():
        return dict(workers={str(p):state(p) for p in ports},shared=shared)
    db = sqlite3.connect(':memory:')
    db.execute('create table scheduler_draining_workers(port primary key)')
    def systemctl(cmd,**kwargs):
        assert cmd[0]=='systemctl'
        port=int(cmd[2].split('@')[1])
        assert db.execute('select port from scheduler_draining_workers').fetchall()==[(port,)]
        if cmd[1]=='stop':
            stopped.append(port)
        else:
            assert cmd[1]=='start'
            pids[port]+=1
    def probe(slot):
        port=slot+8179
        if port==fail_at and pids[port]==101:
            raise RuntimeError('injected PNG failure')
        return pids[port]
    monkeypatch.setattr(driver.live,'inventory',inventory)
    monkeypatch.setattr(driver.live,'worker',state)
    monkeypatch.setattr(driver.live,'show',lambda name,key:str(tmp_path/name) if key=='FragmentPath' else '')
    monkeypatch.setattr(roll,'idle',lambda *a:True)
    monkeypatch.setattr(roll.sp,'run',systemctl)
    monkeypatch.setattr(roll,'probe',probe)
    monkeypatch.setattr(roll,'heartbeat',Mock())
    service=SimpleNamespace(ETC=tmp_path,write=kit.write,system=Mock(),wait_ready=Mock())
    plan=dict(previous=driver.live.tree(old/'worker'),worker=driver.live.tree(new/'worker'),bootstrap='same',
              shared=driver.live.fingerprint(shared),folder_paths_sha256='x')
    if fail_at:
        with pytest.raises(RuntimeError,match='injected'):
            driver.batch(service,new,plan,db,backup)
        assert stopped==[8180,8181,8182,8182]
        assert unit(8182).read_bytes()==(backup/unit(8182).name).read_bytes()
    else:
        driver.batch(service,new,plan,db,backup)
        assert stopped==ports and (backup/'completed.json').is_file()
    assert db.execute('select * from scheduler_draining_workers').fetchall()==[]
    for port in ports:
        assert state(port)['files']==plan['previous' if fail_at and port>=fail_at else 'worker']
