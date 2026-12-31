"""114 staff ingress must not compete with the canvas as an ordinary web order."""
from contextlib import closing, asynccontextmanager
import os
import time
import uuid
import asyncio
import json
import tempfile
from types import SimpleNamespace

import pytest
from aiohttp import web
from monitor import pool_admission as admission, employee_limits as limits
from monitor.security import Denied
from test_direct_gate import gate, leases
from test_employee_api import staff

from deploy import pool_dispatch as pool
from test_pool_dispatch import scheduler


def add(store, owner, api=True):
    job = str(uuid.uuid4())
    pool.admit(store, job, owner, 1, False, 'api' if api else 'web')
    return job


def workers(store):
    ready = {p:dict(pid=os.getpid(), epoch=uuid.uuid4().hex, started=time.time()) for p in pool.PORTS}
    for p, state in ready.items():
        pool.enroll(store, p, state)
    return ready


def test_web_first_even_if_employee_request_arrived_first(tmp_path):
    store = scheduler.SchedulerStore(tmp_path/'jobs.db')
    ready = workers(store)
    api = add(store, 'alice')
    web = add(store, 'bob', False)
    assert pool.next_job(store, ready, 0)[1] == web
    g = gate.ResourceGate(leases.PortLeases(tmp_path/'lease.db'),store,tmp_path)
    g.employee_pool = True
    with closing(g.queue_reader()) as db:
        assert db.execute('SELECT prompt_id FROM scheduler_direct').fetchall()==[(api,)]
        assert db.execute('SELECT prompt_id FROM main.scheduler_direct').fetchall()==[]


@pytest.fixture
def guarded(tmp_path,monkeypatch):
    store = scheduler.SchedulerStore(tmp_path/'jobs.db')
    ready = workers(store)
    lease = leases.PortLeases(tmp_path/'lease.db')
    lease.initialize()
    g = gate.ResourceGate(lease,store,tmp_path)
    g.employee_pool = True
    g.initialize()
    g.metrics = dict(cpu=1,memory=32,free=300,reserved=0,load=1,busy=5,psi=1,queued=0,running=0,idle=8,at=time.time())
    monkeypatch.setattr(gate.shutil,'disk_usage',lambda _:SimpleNamespace(free=300<<30))
    pool.PoolGuard(store,scheduler.direct_capacity,lambda:admission.claim_snapshot(g,gate.pressure))
    return store,ready,g


def test_reserve_four_and_limit_upload_plus_execution(guarded):
    store,ready,g = guarded
    g.configure('admin','',dict(tasks=8,workers=4,heavy=4,prompt_enabled=1))
    upload = g.admit('alice','upload')['key']
    for user in 'abcdef':
        add(store,user)
    assert all(pool.next_job(store,ready,0) for _ in range(3))
    assert not pool.next_job(store,ready,0)
    g.finish(upload,1024)
    assert pool.next_job(store,ready,0)
    assert not pool.next_job(store,ready,0)
    assert g.queue()==dict(queued=0,running=0,idle=4,processing=4,reserved=36)
    assert g.admit('new','prompt')['error']=='api_web_capacity_reserved'
    for user in 'wxyz':
        job = add(store,user,False)
        assert pool.next_job(store,ready,0)[1]==job
    assert g.queue()['idle']==0


def test_web_and_draining_workers(guarded):
    store,ready,g = guarded
    g.configure('admin','',dict(tasks=8,heavy=4,prompt_enabled=1,workers=4))
    api = add(store,'alice')
    web_id = add(store,'web',False)
    assert g.admit('other','prompt')['error']=='api_web_queue_active'
    assert pool.next_job(store,ready,0)[1]==web_id
    with closing(store._connect()) as db,db:
        db.executemany('INSERT INTO scheduler_draining_workers VALUES(?)',[(p,) for p in pool.PORTS[-3:]])
    assert g.queue()['idle']==4
    assert not pool.next_job(store,ready,0)
    with closing(store._connect()) as db,db:
        db.execute('DELETE FROM scheduler_draining_workers')
    assert pool.next_job(store,ready,0)[1]==api
    add(store,'bob')
    assert not pool.next_job(store,ready,0)


def test_pressure_and_accepted_recovery(guarded,monkeypatch):
    store,ready,g = guarded
    assert g.admit('a','prompt')['error']=='api_prompt_paused'
    g.configure('admin','',dict(prompt_enabled=1))
    assert g.admit('a','prompt',pending=[('job','a')])['error']=='api_user_queue_full'
    assert g.admit('a','prompt',pending=[('job','b'),('job2','c')])['error']=='api_global_queue_full'
    for field,value,reason in [('memory',2,'api_memory_low'),('busy',88,'api_disk_io_busy'),
                               ('at',0,'api_resource_monitor_unavailable'),('cpu',99,'api_cpu_busy')]:
        saved = g.metrics[field]
        g.metrics[field] = value
        assert g.admit('a','prompt')['error']==reason
        g.metrics[field] = saved
    with monkeypatch.context() as m:
        m.setattr(gate.shutil,'disk_usage',lambda _:SimpleNamespace(free=101<<30))
        assert g.admit('a','prompt')['error']=='api_disk_reservation_failed'
    job = add(store,'a')
    g.metrics['memory'] = 2
    assert not pool.next_job(store,ready,0)
    g.metrics['memory'] = 32
    g.configure('admin','',dict(prompt_enabled=0))
    port,claimed,claim,_ = pool.next_job(store,ready,0)
    assert claimed==job
    store.suspend(job,port,claim_id=claim,keep_last_port=True)
    assert g.queue()['reserved']==9
    g.configure('admin','',dict(tasks=1,waiting=1,prompt_enabled=1))
    assert g.admit('other','prompt',pending=[('pending','b')])['error']=='api_global_queue_full'
    with pytest.raises(ValueError):
        g.configure('admin','',dict(workers=8))
    assert store.resume(job,expected_round=1)
    def offline():
        raise OSError
    pool.PoolGuard(store,scheduler.direct_capacity,offline)
    with closing(store._connect()) as db:
        db.executemany('INSERT INTO scheduler_draining_workers VALUES(?)',[(p,) for p in pool.PORTS[-5:]])
    assert g.queue()['idle']==3
    port,claimed,claim,_ = pool.next_job(store,ready,1)
    assert claimed==job
    assert store.complete(job,port,True,claim_id=claim)
    assert g.queue()['reserved']==0
    add(store,'b')
    assert not pool.next_job(store,ready,0)
    job = add(store,'c',False)
    assert pool.next_job(store,ready,0)[1]==job


@asynccontextmanager
async def socket_service(g):
    with tempfile.TemporaryDirectory(dir='/tmp') as directory:
        path = directory+'/gate.sock'
        runner = web.AppRunner(admission.service(g,os.geteuid(),gate.ERRORS,gate.pressure))
        await runner.setup()
        try:
            await web.UnixSite(runner,path).start()
            yield limits.Limits(path)
        finally:
            await runner.cleanup()


@pytest.mark.asyncio
async def test_private_admission_and_dedup(guarded,tmp_path):
    from monitor import employee_jobs,canvas_tracking
    from monitor.store import Store
    _,_,g = guarded
    path = Store(tmp_path/'monitor.db').path
    canvas_tracking.install(path)
    employee_jobs.install(path)
    ident = dict(uid='u',key='tag',device='device')
    body = {'prompt':{}}
    def req():
        class Request(dict):
            content_length = 1
        return Request(user_id='u',security=dict(ip='127.0.0.1'))
    async with socket_service(g) as client:
        with pytest.raises(Denied,match='api_resource_monitor_unavailable'):
            await client.call('policy','u',change={'action':'direct'})
        with pytest.raises(limits.Refusal,match='api_prompt_paused'):
            await client.admit(req(),'prompt')
        g.configure('admin','',dict(prompt_enabled=1))
        async def submit(rid):
            request = req()
            pid,fresh = await client.reserve(request,SimpleNamespace(path=path),rid,employee_jobs.content_digest(body),2,
                lambda:employee_jobs.reserve(path,ident,1,rid,body,2))
            if fresh:
                lease = request['resource_lease']
                lease.audit.update(prompt_id=pid,nodes=1)
                await lease.close(200)
            return pid,fresh
        replies = await asyncio.gather(*(submit('order') for _ in range(100)))
        assert len(set(pid for pid,_ in replies))==1 and sum(n for _,n in replies)==1
        with pytest.raises(limits.Refusal,match='api_task_rate_limited') as exc:
            await submit('other')
        assert 0 < exc.value.delay <= 60
        lease = await client.admit(req(),'upload')
        await lease.renew()
        await lease.close(200)
        with pytest.raises(limits.Refusal,match='api_user_rate_limited'):
            await client.admit(req(),'upload')
        await client.web_upload('editor:test',lambda:asyncio.sleep(0))
        with g.store.connect() as db:
            assert not db.execute('SELECT 1 FROM direct_calls WHERE expires>0').fetchall()
            assert db.execute('SELECT count(*) FROM direct_prompt_audit').fetchone()[0]==1
            assert db.execute('SELECT count(*) FROM direct_denials').fetchone()[0]>=3
        g.configure('admin','u',dict(enabled=0))
        with pytest.raises(limits.Refusal,match='api_user_disabled'):
            await submit('order')
    with pytest.raises(Denied,match='api_resource_monitor_unavailable'):
        await client.admit(req(),'upload')
