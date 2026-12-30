"""Offline bidirectional compatibility exercise using two independently exported Git trees."""
import importlib.util
import json
import os
import shutil
import time
import uuid
from pathlib import Path

import pytest


def modules(prefix):
    root = Path.cwd()/prefix.rstrip('.')
    spec = importlib.util.spec_from_file_location('scheduler',root/'utils/scheduler_store.py')
    db = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(db)
    return importlib.import_module(prefix+'deploy.pool_calls'), importlib.import_module(prefix+'deploy.pool_dispatch'), db


@pytest.mark.asyncio
@pytest.mark.parametrize('creator,resumer', [('old','old'),('old','new'),('new','new'),('new','old')])
async def test_mixed(creator,resumer,monkeypatch,tmp_path):
    if not (Path.cwd()/'previous/deploy/pool_calls.py').is_file():
        pytest.skip('Use regression --offline --suite candidate --oracle <stable> for two Git trees')
    versions = {'old':modules('previous.'), 'new':modules('')}
    a, dispatch, db = versions[creator]
    b, recovery, reopened = versions[resumer]
    def store(module):
        return module.SchedulerStore(tmp_path/'scheduler.sqlite3', resource_concurrency_limits={'api':2})
    original = store(db)
    ready = {p:dict(pid=os.getpid(),epoch=uuid.uuid4().hex,started=time.time()) for p in (8180,8183)}
    for port,state in ready.items():
        dispatch.enroll(original,port,state)
    job = str(uuid.uuid4())
    dispatch.admit(original,job,'synthetic',2,False)
    first, ident, claim, home = dispatch.next_job(original,ready,0)
    assert (first,ident,home)==(8180,job,8181)
    sent = []
    def exchange(prompt,node,name,src,dst):
        assert a.rpc.wire.load(src)=={'prompt':'synthetic'}
        sent.append((prompt,node))
        a.rpc.wire.dump((node,),dst)
    for rpc in {a.rpc,b.rpc}:
        monkeypatch.setattr(rpc,'exchange',exchange)
    name = a.rpc.AGENT
    graph = {'16':dict(class_type=name)}
    ids = [a.call_id('16',i,n) for i,n in [(0,0),(1,0),(0,1)]]
    def invoke(plan,node):
        return plan.invoke(job,node,name,{'prompt':'synthetic'},roots=(),media_dir=plan.root)
    initial = tmp_path/'8180'
    initial.mkdir()
    (initial/'private').mkdir()
    plan = a.Plan(job,initial,graph)
    for node in ids:
        assert invoke(plan,node) is None
    ledger = a.Ledger(tmp_path)
    folder = ledger.create(job)
    for path in plan.files.glob('*.req'):
        shutil.copyfile(path,folder/'private'/path.name)
    assert ledger.stage(job,claim,graph,plan.stage(claim))==1
    original.suspend(job,first,claim_id=claim,keep_last_port=True)
    assert not dispatch.snapshot(original)[0]
    ledger.advance(job,claim)
    await ledger.active[job]
    ledger.io.shutdown()
    assert sorted(sent)==sorted((job,node) for node in ids)
    # Read the old database, checkpoint, request IDs and replies using the other tree.
    current = store(reopened)
    assert current.get_job(job)['status']=='waiting'
    restored = b.Ledger(tmp_path)
    assert restored.advance(job,claim)==dict(ready=True,round=1)
    assert current.resume(job,expected_round=1) and not current.resume(job,expected_round=1)
    second, ident, new_claim, destination = recovery.next_job(current,ready,3)
    assert (second,ident,destination)==(8183,job,home)
    record, files = restored.export(job,1)
    other = tmp_path/'8183'
    (other/'private').mkdir(parents=True)
    for role,file in files:
        shutil.copyfile(restored.path(job)/role/file,other/role/file)
    replay = b.Plan(job,other,graph,json.loads(json.dumps(record)))
    for i,n in [(0,0),(1,0),(0,1)]:
        node = b.call_id('16',i,n)
        b.deliver(restored.path(job),job,node,name)
        assert invoke(replay,node)==(node,)
    assert not replay.pending and len(sent)==3
    assert current.complete(job,second,True,claim_id=new_claim)
    assert original.get_job(job)['status']=='completed'
    assert not recovery.snapshot(current)[0]
    restored.io.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize('resume', [False, True])
async def test_stale_dispatch_snapshot_cannot_fail_parked_job(tmp_path, resume):
    # inspect() awaits the worker after reading a running snapshot. By the time
    # it schedules reconciliation, the original settle task can have released it.
    from unittest.mock import AsyncMock
    _, dispatch, db = modules('')
    store = db.SchedulerStore(tmp_path/'scheduler.sqlite3', resource_concurrency_limits={'api':2})
    ready = {p:dict(pid=os.getpid(), epoch=uuid.uuid4().hex, started=time.time()) for p in (8180,8183)}
    for port,state in ready.items():
        dispatch.enroll(store,port,state)
    job = str(uuid.uuid4())
    dispatch.admit(store,job,'synthetic',1,False)
    args = dispatch.next_job(store,ready,0)
    port,_,claim,_ = args
    active,_ = dispatch.snapshot(store)
    assert active[port]['claim_id'] == claim
    store.suspend(job,port,claim_id=claim,keep_last_port=True)
    if resume:
        assert store.resume(job,expected_round=1)
        assert dispatch.next_job(store,ready,3)[0] == 8183
    driver = dispatch.Dispatch(store,{})
    driver.state = AsyncMock(return_value=dict(phase='idle',current=None))

    async def home(port, path, **kwargs):
        if path == 'home/receipt/'+job:
            return {'receipt':None}
        raise AssertionError('stale claim attempted '+path)

    driver.call = AsyncMock(side_effect=home)
    await driver.settle(*args,fresh=False)
    driver.call.assert_not_awaited()
    assert store.get_job(job)['status'] == ('running' if resume else 'waiting')
