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


def test_four_distinct_accounts_two_each(guarded):
    store,ready,g = guarded
    g.configure('admin','',dict(pool_users=4,user_tasks=2,user_waiting=2,waiting=8,
                                tasks=8,workers=0,heavy=8,prompt_enabled=1))
    with pytest.raises(ValueError):
        g.configure('admin','',dict(heavy=9))
    with closing(store._connect()) as db,db:
        # An owner who ran yesterday must be offered a first slot before another's second.
        db.execute("INSERT INTO scheduler_direct_turn VALUES('d',?)",(time.time()+1,))
    jobs = {add(store,u):u for u in 'aabbccdd'}
    assert g.admit('e','prompt')['error']=='api_employee_users_full'
    order = [jobs[pool.next_job(store,ready,0)[1]] for _ in range(8)]
    assert sorted(order[:4])==sorted(order[4:])==list('abcd')
    assert g.queue()['idle']==0
    assert not pool.next_job(store,ready,0)


def test_four_users_include_parked_and_pending(guarded):
    store,ready,g = guarded
    g.configure('admin','',dict(pool_users=4,waiting=8,tasks=8,prompt_enabled=1))
    job=add(store,'a')
    port,_,claim,_=pool.next_job(store,ready,0)
    store.suspend(job,port,claim_id=claim,keep_last_port=True)
    add(store,'b')
    pending=[('1','c'),('2','d')]
    assert g.admit('e','prompt',pending=pending)['error']=='api_employee_users_full'
    assert 'key' in g.admit('a','prompt',pending=pending)
    store.set_user_limit('a',1)
    web=add(store,'a',False)
    assert store.resume(job,expected_round=1)
    port,selected,claim,_=pool.next_job(store,ready,0)
    assert selected==job
    assert store.complete(job,port,True,claim_id=claim)
    assert pool.next_job(store,ready,0)[1]==web


def test_sdk_separate_intervals_and_backoff(monkeypatch,tmp_path):
    from test_employee_client import ComfyClient,APIError
    now=[0]
    calls=[]
    def wait(delay):
        now[0]+=delay
    def transport(method,path,**kw):
        calls.append((path,now[0]))
        if path.endswith('/capabilities'):
            return dict(intervals=dict(upload=60,task_interval=60,poll=5,history=15))
        if path.endswith('/prompt'):
            raise APIError('service_unavailable')
        if path.startswith('/am/api/requests/'):
            return dict(prompt_id='one')
        if path.startswith('/history/') and calls.count((path,now[0]))==1 and now[0]==5:
            raise APIError('api_user_poll_limited',retry_after=2,retryable=True)
        return {}
    monkeypatch.setattr('comfy_am.time',SimpleNamespace(monotonic=lambda:now[0],time=lambda:now[0],sleep=wait))
    c=ComfyClient(transport,tmp_path/'client.db')
    c.capabilities()
    c.call('POST','/upload/image')
    assert c.submit({'1':dict(class_type='PreviewImage',inputs={})},'original').prompt_id=='one'
    assert now[0]==0 and calls.count(('/am/api/prompt',0))==1
    c.call('GET','/api/jobs/one')
    c.call('GET','/history/one')
    assert now[0]==7
    c.call('POST','/upload/video')
    assert now[0]==60


def test_last_slot_serialized_across_upload_and_dispatch(guarded,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    store,ready,g=guarded
    job=add(store,'a')
    signal=threading.Event()
    def upload():
        signal.set()
        return g.admit('b','upload')
    with ThreadPoolExecutor(1) as executor:
        def race():
            snapshot=admission.claim_snapshot(g,gate.pressure)
            results.append(executor.submit(upload))
            assert signal.wait(1)
            assert not results[0].done()
            return snapshot
        results=[]
        pool.PoolGuard(store,scheduler.direct_capacity,race)
        assert pool.next_job(store,ready,0)[1]==job
        assert results[0].result(timeout=2)['error']=='api_processing_busy'
    with store.admission_lock() as held:
        assert held
        add(store,'other')
        assert not pool.next_job(store,ready,0)
        web=add(store,'web',False)
        assert pool.next_job(store,ready,0)[1]==web
    original=os.open
    def unavailable(path,*args,**kwargs):
        if str(path).endswith('.employee.lock'):
            raise PermissionError
        return original(path,*args,**kwargs)
    monkeypatch.setattr(os,'open',unavailable)
    assert g.admit('b','upload')['error']=='api_processing_busy'
    web=add(store,'web2',False)
    assert pool.next_job(store,ready,0)[1]==web
    assert not pool.next_job(store,ready,0)


@pytest.mark.asyncio
@pytest.mark.parametrize('reserve',[0,4])
async def test_four_accounts_via_socket(guarded,tmp_path,reserve):
    from monitor import employee_jobs,canvas_tracking
    from monitor.store import Store
    store,ready,g=guarded
    path=Store(tmp_path/'monitor.db').path
    canvas_tracking.install(path)
    employee_jobs.install(path)
    g.configure('admin','',dict(pool_users=4,user_tasks=2,user_waiting=2,waiting=8,
                                tasks=8,workers=reserve,heavy=8,prompt_enabled=1))
    clock=[time.time()]
    g.clock=lambda:clock[0]
    class Request(dict):
        content_length=20
    async with socket_service(g) as client:
        async def submit(uid,rid):
            request=Request(user_id=uid,security=dict(ip='127.0.0.1'))
            body={'prompt':{}}
            ident=dict(uid=uid,key='tag',device='test')
            pid,fresh=await client.reserve(request,SimpleNamespace(path=path),rid,employee_jobs.content_digest(body),2,
                  lambda:employee_jobs.reserve(path,ident,1,rid,body,2))
            assert fresh
            pool.admit(store,pid,uid,1,False,'api')
            await request['resource_lease'].close(200)
        await asyncio.gather(*(submit(uid,'first') for uid in 'abcd'))
        with pytest.raises(limits.Refusal,match='api_employee_users_full'):
            await submit('e','first')
        with pytest.raises(limits.Refusal,match='api_task_rate_limited'):
            await submit('a','second')
        clock[0]+=61
        g.metrics['at']=clock[0]
        with closing(store._connect()) as db,db:
            db.execute('UPDATE scheduler_workers SET last_heartbeat=?',(clock[0],))
        await asyncio.gather(*(submit(uid,'second') for uid in 'abcd'))
        with pytest.raises(Denied,match='api_inflight_limit'):
            await submit('a','third')
        clock[0]=g.metrics['at']=time.time()
        assert all(pool.next_job(store,ready,0) for _ in range(8-reserve))
        assert not pool.next_job(store,ready,0)
        with closing(store._connect()) as db:
            counts=dict(db.execute("SELECT owner_id,count(*) FROM scheduler_jobs WHERE status='running' GROUP BY owner_id"))
        assert counts==dict.fromkeys('abcd',1 if reserve else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize('reserve',[4,0])
async def test_four_employee_https_admissions(guarded,staff,tmp_path,monkeypatch,reserve):
    """Real TLS, policy, durable gateway handoff and claim. Only Worker response and time are synthetic."""
    from functools import partial
    import aiohttp
    import pyotp
    from aiohttp.test_utils import TestServer,unused_port
    from monitor import staff_114,canvas_114,canvas_accounts,canvas_tracking,pool_gateway
    from monitor.security import employee
    from monitor.security.admin import write_policy
    from monitor.store import Store
    from test_api_keys import tls_pair
    store,ready,g=guarded
    g.configure('admin','',dict(pool_users=4,user_tasks=2,user_waiting=2,waiting=8,tasks=8,
                                workers=reserve,heavy=8,prompt_enabled=1,queries=20))
    auth,ctx,_=staff
    auth.context=lambda *args:staff_114.Staff.context(auth,*args)
    auth.users_db.get_user=lambda user_id:(user_id,dict(username=user_id,passkey_only=True,admin=False))
    monkeypatch.setattr(canvas_accounts,'account',partial(canvas_accounts.account,path=tmp_path/'assign.db'))
    tls,_,pem,_=tls_pair(tmp_path)
    clients={}
    with auth.store.db(True) as db:
        write_policy(db,'',dict(employee_inflight=2))
        for uid in 'cdefg':
            directory=tmp_path/uid
            directory.mkdir()
            _,client,ca,fp=tls_pair(directory,uid)
            tls.load_verify_locations(cadata=ca.decode())
            client.load_verify_locations(cadata=pem.decode())
            otp=pyotp.TOTP(pyotp.random_base32())
            clients[uid]=(client,fp,otp)
            db.execute("INSERT INTO sessions VALUES(?,?,?,0,'','127.0.0.1','443',0,0,?,0)",(uid,uid,uid,time.time()+3600))
            db.execute('INSERT INTO factors VALUES(?,?,1,1,0)',(uid,auth.store.seal(uid,otp.secret)))
            db.execute("INSERT INTO enrollments(id,uid,username,cert,state) VALUES(?,?,?,?, 'active')",(uid,uid,uid,fp))
            db.execute('INSERT INTO device_requests(id,expires) VALUES(?,?)',(uid,time.time()+600))
            write_policy(db,uid,dict(employee_api=True,program=True))
    monkeypatch.setenv('AM114_VERIFIED_DEVICE_CERTS',' '.join(fp for _,fp,_ in clients.values()))
    path=Store(tmp_path/'monitor.sqlite3').path
    canvas_tracking.install(path)
    async def accepted(request,*args,**kwargs):
        return web.json_response(dict(prompt_id=request['canvas_prompt_id']))
    monkeypatch.setattr(canvas_114,'dispatch',accepted)
    async def handoff(*args,**kwargs):
        pool.admit(store,*args,**kwargs)
        return True
    tracker=pool_gateway.PoolTracker(path,auth,post=handoff)
    clock=[time.time()]
    g.clock=lambda:clock[0]
    port=unused_port()
    host=f'127.0.0.1:{port}'
    base='https://'+host
    headers={}
    async with socket_service(g) as limiter,aiohttp.ClientSession() as session:
        tracker.limits=limiter
        site=TestServer(staff_114.application(auth,host,['127.0.0.0/8'],'shared',tracking=tracker),port=port)
        await site.start_server(ssl=tls)
        try:
            for uid,(cert,fp,otp) in clients.items():
                employee.portal(auth,dict(ctx,certificate=fp),uid,uid,'apply',otp.now())
                r=await session.post(base+'/am/api/activate',ssl=cert,headers={'X-AM-Install':'1'})
                assert r.status==200
                headers[uid]={'Authorization':'Bearer '+(await r.json())['credential']}
                r=await session.get(base+'/am/api/me',ssl=cert,headers=headers[uid])
                assert r.status==200
                await r.read()
            async def order(uid,rid):
                r=await session.post(base+'/am/api/prompt',ssl=clients[uid][0],
                    headers={**headers[uid],'Idempotency-Key':rid},json={'prompt':{}})
                data=await r.json()
                return data.get('error',r.status)
            assert await asyncio.gather(*(order(u,'first') for u in 'cdef'))==[200]*4
            assert await order('g','first')=='api_employee_users_full'
            assert await order('c','early')=='api_task_rate_limited'
            clock[0]+=61
            g.metrics['at']=clock[0]
            with closing(store._connect()) as db,db:
                db.execute('UPDATE scheduler_workers SET last_heartbeat=?',(clock[0],))
            assert await asyncio.gather(*(order(u,'second') for u in 'cdef'))==[200]*4
            assert await order('c','third')=='api_inflight_limit'
            assert await order('c','first')==200
            clock[0]=g.metrics['at']=time.time()
            assert all(pool.next_job(store,ready,0) for _ in range(8-reserve))
            assert not pool.next_job(store,ready,0)
            with closing(store._connect()) as db:
                assert db.execute('SELECT count(*) FROM scheduler_jobs').fetchone()[0]==8
                counts=dict(db.execute("SELECT owner_id,count(*) FROM scheduler_jobs WHERE status='running' GROUP BY owner_id"))
                assert counts==dict.fromkeys('cdef',1 if reserve else 2)
        finally:
            await site.close()


def test_outage_respects_upload_renewal_before_parked_claim(guarded):
    store,ready,g=guarded
    job=add(store,'a')
    port,_,claim,_=pool.next_job(store,ready,0)
    store.suspend(job,port,claim_id=claim,keep_last_port=True)
    key=g.admit('b','upload')['key']
    assert store.resume(job,expected_round=1)
    def unavailable():
        raise OSError
    pool.PoolGuard(store,scheduler.direct_capacity,unavailable)
    assert not pool.next_job(store,ready,0)
    path=store.database+'.employee.lock'
    old=time.time()-200
    os.utime(path,(old,old))
    assert g.renew(key,upload=True)
    assert not pool.next_job(store,ready,0)
    g.finish(key,1)
    assert not pool.next_job(store,ready,0)
    os.utime(path,(old,old))
    assert pool.next_job(store,ready,0)[1]==job
