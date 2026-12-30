import asyncio
from pathlib import Path
import shutil
import uuid

import pytest

from deploy import pool_calls as calls

QWEN = calls.rpc.AGENT
WAN = 'HappyWan Preview Reference To Video'
GRAPH = {'16': dict(class_type=QWEN), '20': dict(class_type=WAN)}


def invoke(plan, name, node):
    return plan.invoke(plan.job, node, name, {'prompt':'synthetic'}, roots=(), media_dir=plan.root)


def stage(ledger, plan, claim):
    root = ledger.create(plan.job)
    for file in plan.files.glob('*.req'):
        shutil.copyfile(file, root/'private'/file.name)
    return ledger.stage(plan.job, claim, GRAPH, plan.stage(claim))


def resume(ledger, job, generation, path):
    path.mkdir()
    (path/'private').mkdir()
    record, files = ledger.export(job, generation)
    for role, name in files:
        shutil.copyfile(ledger.path(job)/role/name, path/role/name)
    return calls.Plan(job, path, GRAPH, record)


@pytest.mark.asyncio
async def test_two_rounds_replay_remote_results_on_different_workers(tmp_path, monkeypatch):
    home = calls.Ledger(tmp_path)
    job, first, second = str(uuid.uuid4()), uuid.uuid4().hex, uuid.uuid4().hex
    invocations = []
    def fake(prompt, node, name, source, target):
        assert calls.rpc.wire.load(source)=={'prompt':'synthetic'}
        invocations.append((prompt,node))
        calls.rpc.wire.dump((node,), target)
    monkeypatch.setattr(calls.rpc,'exchange',fake)
    plan = resume(home, job, 0, tmp_path/'8180')
    assert invoke(plan, QWEN, '16') is None
    assert stage(home, plan, first)==stage(home, plan, first)==1
    assert invocations == []
    with pytest.raises(ValueError): home.export(job, 1)
    with pytest.raises(ValueError): home.advance(job, second)
    for _ in range(4):
        assert home.advance(job,first)['round']==1
    await home.active[job]
    assert home.advance(job,first)==dict(ready=True,round=1)
    home = calls.Ledger(tmp_path)
    assert home.advance(job,first)['ready']
    plan = resume(home, job, 1, tmp_path/'8187')
    assert invoke(plan, QWEN, '16')==('16',)
    assert invoke(plan, WAN, '20') is None
    assert stage(home,plan,second)==2
    with pytest.raises(ValueError): home.advance(job,first)
    home.advance(job,second)
    await home.active[job]
    assert home.advance(job,second)['ready']
    plan = resume(home, job, 2, tmp_path/'8183')
    assert invoke(plan, QWEN, '16')==('16',)
    assert invoke(plan, WAN, '20')==('20',)
    assert not plan.pending and invocations==[(job,'16'),(job,'20')]
    with pytest.raises(ValueError): home.export(job,1)
    (home.path(job)/'state.json').unlink()
    with pytest.raises(ValueError): home.export(job,2)
    home.discard(job)
    assert not home.path(job).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('interrupted',[True,False])
async def test_unknown_attempt_never_submits_again(tmp_path,monkeypatch,interrupted):
    ledger=calls.Ledger(tmp_path)
    job, claim=str(uuid.uuid4()),uuid.uuid4().hex
    attempts=[]
    def fail(*args):
        attempts.append(1)
        raise calls.rpc.faults.Failure('private error','upload')
    monkeypatch.setattr(calls.rpc,'exchange',fail)
    plan=resume(ledger,job,0,tmp_path/'8184')
    assert invoke(plan,QWEN,'16') is None
    stage(ledger,plan,claim)
    if interrupted:
        (ledger.path(job)/'private'/(calls.key('16')+'.sent')).touch()
    ledger=calls.Ledger(tmp_path)
    ledger.advance(job,claim)
    await ledger.active[job]
    assert ledger.advance(job,claim)['ready']
    calls.deliver(ledger.path(job),job,'16',QWEN)
    plan=resume(ledger,job,1,tmp_path/'8182')
    with pytest.raises(RuntimeError, match='AM114:unknown' if interrupted else 'AM114:upload'):
        invoke(plan,QWEN,'16')
    assert len(attempts)==(0 if interrupted else 1)
    assert not plan.pending


def test_foreign_job_and_rewritten_method_rejected(tmp_path):
    job=str(uuid.uuid4())
    plan=calls.Plan(job,tmp_path,GRAPH)
    with pytest.raises(ValueError): invoke(plan,WAN,'16')
    with pytest.raises(ValueError): invoke(plan,QWEN,'../16')
    with pytest.raises(ValueError): plan.invoke('other','16',QWEN,{},roots=(),media_dir=tmp_path)
    with pytest.raises(RuntimeError, match='AM114:media'):
        plan.invoke(job,'16',QWEN,{'source_url':'/unsafe/path'},roots=(),media_dir=tmp_path)
    assert not plan.pending


@pytest.mark.asyncio
async def test_mapped_and_repeated_calls_replay_once(tmp_path, monkeypatch):
    home = calls.Ledger(tmp_path)
    job, claim = str(uuid.uuid4()), uuid.uuid4().hex
    ids = [calls.call_id('16', i, n) for i,n in ((0,0),(1,0),(0,1))]
    assert ids[0] == '16' and len(set(ids)) == 3
    assert calls.call_id(ids[1],0,0) not in ids
    sent = []
    def exchange(prompt,node,name,src,dst):
        sent.append(node)
        calls.rpc.wire.dump((node,),dst)
    monkeypatch.setattr(calls.rpc,'exchange',exchange)
    first = resume(home,job,0,tmp_path/'first')
    for node in ids:
        assert invoke(first,QWEN,node) is None
    with pytest.raises(ValueError):
        invoke(first,QWEN,calls.call_id('20',1,0))
    assert stage(home,first,claim) == 1
    home.advance(job,claim)
    await home.active[job]
    recovered = resume(home,job,1,tmp_path/'next')
    for node in reversed(ids):
        calls.deliver(home.path(job),job,node,QWEN)
        assert invoke(recovered,QWEN,node) == (node,)
    assert sorted(sent) == sorted(ids) and not recovered.pending
