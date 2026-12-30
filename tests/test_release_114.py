from pathlib import Path
import sqlite3
from types import SimpleNamespace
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
    before = dict(workers={str(p):dict(source='old',files={'a':'old'},bootstrap='x',newer=[]) for p in driver.live.PORTS}, shared={})
    plan = dict(previous={'a':'old'},worker={'a':'new'},bootstrap='x',shared=driver.live.fingerprint({}))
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
