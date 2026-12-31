"""Run in a clean Linux network namespace with only loopback and a temporary HOME."""
import asyncio
from contextlib import closing
from functools import partial
import json
import multiprocessing
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time

ROOT=Path(__file__).resolve().parents[2]
sys.path[:0]=[str(ROOT),str(ROOT/'tests'),str(ROOT/'client')]


def worker(state,port,standby=None):
    if standby is not None and not standby.wait(240):
        return
    old = port in OLD
    if old:
        assert 'deploy' not in sys.modules
        sys.path.insert(0,sys.argv[2])
    from deploy import native_media
    assert Path(native_media.__file__).resolve().parent.parent==(Path(sys.argv[2]) if old else ROOT)
    native_media.BASE=state.parent/'native'
    os.environ.update(AM114_NATIVE_ACCOUNTS=str(state.parent/'accounts.json'),AM114_NATIVE_PORT=str(port))
    for name in ('employee-a','employee-b'):
        (native_media.BASE/'input'/name).mkdir(parents=True,exist_ok=True)
        (native_media.BASE/'temp'/str(port)/'temp'/name).mkdir(parents=True,exist_ok=True)
    (native_media.BASE/'output').mkdir(parents=True,exist_ok=True)
    import execution,server,nodes,folder_paths
    from app.assets.manager import default_asset_manager
    from aiohttp import web
    from deploy import pool_worker,canvas_114,canvas_workspace,business_nodes,pool_home,canvas_media
    import shutil
    assert Path(pool_worker.__file__).resolve().parent==Path(native_media.__file__).resolve().parent
    canvas_media.FFMPEG,canvas_media.FFPROBE=shutil.which('ffmpeg'),shutil.which('ffprobe')
    loop=asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    state.mkdir(exist_ok=True)
    for name in ('input','output','temp','user'):
        (state/name).mkdir(exist_ok=True)
        getattr(folder_paths,'set_'+name+'_directory')(str(state/name))
    manager=default_asset_manager()
    s=server.PromptServer(loop,manager)
    s.add_routes()
    business_nodes.install(nodes)
    private=s.prompt_queue
    w=pool_worker.Worker(private,state,port)
    s.prompt_queue=execution.PromptQueue(s)
    canvas_workspace.install(s,state)
    home=pool_home.Home(s,state)
    # The synthetic provider never opens a network socket. Plan and Ledger are unmodified.
    from deploy import pool_calls
    from test_pool_calls import WAN,invoke
    def exchange(job,node,name,src,dst):
        assert name==WAN
        with (state.parent/'exchange.log').open('a') as f:
            print(job,node,port,file=f)
        pool_calls.rpc.wire.dump((node,),dst)
    pool_calls.rpc.exchange=exchange
    class ReplayVideo:
        RETURN_TYPES=()
        FUNCTION='run'
        OUTPUT_NODE=True
        CATEGORY='isolated'
        @classmethod
        def INPUT_TYPES(cls):
            return {'required':{'prompt':('STRING',)}}
        def run(self,prompt):
            assert prompt=='synthetic'
            result=invoke(w.plan,WAN,'20')
            with (state.parent/'rounds.log').open('a') as f:
                print(port,w.plan.prior['round'],'old' if old else 'new',file=f)
            if result is None:
                return {'ui':{},'result':()}
            assert result==('20',)
            shutil.copyfile(state.parent/'片段.mp4',Path(folder_paths.get_output_directory())/'result.mp4')
            return {'ui':{'videos':[dict(filename='result.mp4',type='output',subfolder='')]},'result':()}
    nodes.NODE_CLASS_MAPPINGS[WAN]=ReplayVideo
    def consume():
        e=execution.PromptExecutor(s,cache_type=execution.CacheType.NONE,cache_args=dict(ram=0,lru=0,ram_inactive=0),asset_manager=manager)
        while True:
            item,idx=private.get()
            run=e.execute(item[2],item[1],{**item[3],**item[5]},item[4])
            private.task_done(idx,run.history_result,execution.PromptQueue.ExecutionStatus(
                'success' if run.success else 'error',run.success,run.status_messages),lambda p:p[:5])
    threading.Thread(target=consume,daemon=True).start()
    pool_worker.routing(s,w)
    s.app.middlewares.insert(0,business_nodes.business)
    s.app.middlewares.insert(0,canvas_114.guard(os.getuid(),state/'input',s.prompt_queue,canvas_media,canvas_workspace))
    s.app.middlewares.insert(0,pool_worker.gate(os.getuid(),home,w))
    async def run():
        await s.setup()
        runner=web.AppRunner(s.app,access_log=None)
        await runner.setup()
        await web.UnixSite(runner,str(state/'editor.sock')).start()
        await s.publish_loop()
    loop.run_until_complete(run())


def attach_protection(service,scheduler,store,tmp):
    # Real SQLite leases and scheduler. Pressure is synthetic and refreshed only in this namespace.
    from monitor import pool_admission
    from test_direct_gate import gate,leases
    assert [n for _,n in socket.if_nameindex()]==['lo']
    state = leases.PortLeases(tmp/'leases.db')
    state.initialize()
    g = gate.ResourceGate(state,store,tmp)
    g.initialize()
    g.employee_pool = True
    g.configure('admin','',dict(workers=0,disk=1,queries=50,poll=1,history=1,prompt_enabled=1,isolate=1))
    service.PoolGuard(store,scheduler.direct_capacity,lambda:pool_admission.claim_snapshot(g,gate.pressure))
    async def run(app):
        from aiohttp import web
        runner = web.AppRunner(pool_admission.service(g,os.geteuid(),gate.ERRORS,gate.pressure),access_log=None)
        await runner.setup()
        await web.UnixSite(runner,str(tmp/'admission.sock')).start()
        async def sample():
            while True:
                g.metrics = dict(cpu=1,memory=32,free=300,reserved=0,load=1,busy=5,psi=1,queued=0,running=0,idle=3,at=time.time())
                await asyncio.sleep(.5)
        task=asyncio.create_task(sample())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task,return_exceptions=True)
            await runner.cleanup()
    return run


def protected_trial(tmp,base,auth,pool,client,c,posts):
    from PIL import Image
    from test_direct_gate import gate,leases
    from test_canvas_media import sample_image
    from monitor.security.admin import write_policy
    state = leases.PortLeases(tmp/'leases.db')
    g = gate.ResourceGate(state,pool,tmp)
    g.employee_pool = True
    with auth.store.db(True) as db:
        write_policy(db,'',dict(employee_inflight=2))
    caps=c.capabilities()
    assert caps['inflight']==2 and caps['intervals']['task_interval']==caps['intervals']['upload']==60
    assert c.get_nodes(['PreviewImage','LoadImage'])['missing']==[]
    path=tmp/'中文 原图.png'
    path.write_bytes(sample_image())
    image=c.upload(path)
    again=client.post(base+'/upload/image',files={'image':('same.png',path.read_bytes())},timeout=15)
    assert again.status_code==429 and again.json()['error']=='api_user_rate_limited',again.status_code
    assert 0<int(again.headers['Retry-After'])<=60
    graph={'1':dict(class_type='LoadImage',inputs=dict(image=image.name)),
           '2':dict(class_type='PreviewImage',inputs=dict(images=['1',0]))}
    assert c.validate(graph).valid
    job=c.submit(graph,'drop-response')
    assert c.recover('drop-response').prompt_id==job.prompt_id
    job.wait(timeout=25,interval=1)
    assert posts==['drop-response'] and pool.get_job(job.prompt_id)['status']=='completed'
    def post(rid):
        return client.post(base+'/am/api/prompt',json=dict(prompt=graph),headers={'Idempotency-Key':rid},timeout=15)
    assert post('drop-response').json()['prompt_id']==job.prompt_id
    denied=post('another')
    assert denied.status_code==429 and denied.json()['error']=='api_task_rate_limited',denied.status_code
    assert int(denied.headers['Retry-After'])==denied.json()['retry_after']>0
    g.configure('admin','',dict(prompt_enabled=0))
    assert not c.me()['submit'] and post('paused').json()['error']=='api_prompt_paused'
    files=job.download_all(tmp/'pause')
    with Image.open(files[0]) as png:
        png.load()
        assert png.size==(12,5)
    g.configure('admin','u',dict(download=0))
    assert client.get(base+'/view',params=job.outputs()[0],timeout=10).json()['error']=='api_permission_denied'
    g.configure('admin','',dict(enabled=0))
    assert client.get(base+'/am/api/me',timeout=10).json()['error']=='api_globally_disabled'
    with closing(pool._connect()) as db:
        assert db.execute('SELECT count(*) FROM scheduler_jobs').fetchone()[0]==1
    with state.connect() as db:
        assert db.execute('SELECT count(*) FROM direct_denials').fetchone()[0]>=5
        assert db.execute("SELECT count(*) FROM direct_stats WHERE kind IN ('upload','download')").fetchone()[0]==2
    print('PASS real mTLS, one upload, independent 60s cooldowns, lost response, one order, reload policy, pause, download PNG, denial accounting, paid_calls=0',flush=True)


def exercise(tmp,base,pem,auth,otp,pool,index,restart,restart_home):
    import requests
    from PIL import Image
    from monitor.security.admin import write_policy
    from comfy_am import ComfyClient, APIError
    from test_canvas_media import sample_image,sample_audio,sample_video
    import shutil
    client=requests.Session()
    client.trust_env=False
    client.cert=str(tmp/'pair.pem')
    client.verify=str(pem)
    def apply(session):
        r=session.post(base+'/am/employee',headers={'Origin':base,'Cookie':'trial=web'},
                       json=dict(action='apply',otp=otp.now()),timeout=10)
        assert r.status_code==200 and r.json()['state']=='pending'
    apply(client)
    activation=client.post(base+'/am/api/activate',headers={'X-AM-Install':'1'},timeout=10)
    assert activation.status_code==200
    client.headers['Authorization']='Bearer '+activation.json()['credential']
    posts=[]
    def call(method,path,*,body=None,rid=None,upload=None,download=None):
        headers={'Idempotency-Key':rid} if rid else {}
        files={'image':(upload.name,upload.read_bytes())} if upload else None
        if path=='/am/api/prompt':
            posts.append(rid)
        try:
            r=client.request(method,base+path,headers=headers,files=files,json=body,timeout=30,allow_redirects=False,stream=True)
        except requests.ConnectionError:
            assert rid=='drop-response' and len(posts)==1
            client.close()
            restart()
            raise TimeoutError from None
        if not r.ok:
            raise APIError(r.json().get('error','http_error'),status=r.status_code)
        if download:
            with download.open('xb') as f:
                for block in r.iter_content(65536):
                    f.write(block)
            return {}
        return r.json()
    c=ComfyClient(call,tmp/'sdk.sqlite3')
    assert c.me()['device_valid']
    if (tmp/'protected').exists():
        return protected_trial(tmp,base,auth,pool,client,c,posts)
    info=c.get_nodes(['EmptyImage','PreviewImage','LoadImage','NoSuchNode'])
    assert info['missing']==['NoSuchNode'],info['missing']
    assert c.search_nodes('image')
    single=client.get(base+'/object_info/EmptyImage',timeout=10)
    assert single.status_code==200 and set(single.json())=={'EmptyImage'}
    assert client.get(base+'/object_info/EmptyImage',headers={'If-None-Match':single.headers['ETag']},timeout=10).status_code==304
    print('registered',len(c.list_nodes()),flush=True)
    graph=json.loads((ROOT/'examples/employee-preview.json').read_text())
    graph['1']['inputs']['width']=-1
    assert not c.validate(graph).valid
    bad=client.post(base+'/am/api/prompt',json=dict(prompt=graph),headers={'Idempotency-Key':'bad-input'},timeout=15)
    assert bad.status_code==400 and bad.json().get('node_errors'),bad.status_code
    graph['1']['inputs']['width']=64
    assert c.validate(graph).valid
    with closing(pool._connect()) as db:
        assert not db.execute('select count(*) from scheduler_jobs').fetchone()[0]
    job=c.submit(graph,'drop-response')
    assert c.recover(job.request_id).prompt_id==job.prompt_id
    job.wait(timeout=25,interval=.5)
    paths=job.download_all(tmp/'out')
    assert len(paths)==1 and Image.open(paths[0]).size==(64,48)
    assert posts==['drop-response']
    for _ in range(100):
        with closing(index.connect()) as db:
            if not db.execute('SELECT 1 FROM canvas_pending WHERE prompt_id=?',(job.prompt_id,)).fetchone():
                break
        time.sleep(.1)
    else:
        raise AssertionError('gateway did not reconcile the original handoff')
    assert pool.get_job(job.prompt_id)['status']=='completed'
    with auth.store.db(True) as db:
        write_policy(db,'',dict(pause_api_submit=True))
    assert not c.me()['submit'] and job.download_all(tmp/'again')
    try:
        c.submit(graph)
        raise AssertionError('pause')
    except APIError as exc:
        assert exc.data['error']=='api_prompt_paused'
    with auth.store.db(True) as db:
        write_policy(db,'',dict(pause_api_submit=False))
    for name,content in [('测试 原件.png',sample_image()),('片段.mp4',sample_video(shutil.which('ffmpeg'))),('声音.wav',sample_audio())]:
        f=tmp/name
        f.write_bytes(content)
        result=c.upload(f)
        assert result.name in c.uploads()
        target=tmp/('back-'+name)
        call('GET','/view?type=input&filename='+result.name,download=target)
        assert target.read_bytes()==content
        if name.endswith('png'):
            image=result.name
            assert c.upload(f).name!=image
    import io
    mask=io.BytesIO()
    Image.new('RGBA',(12,5),(0,0,0,77)).save(mask,format='PNG')
    reply=client.post(base+'/upload/mask',files={'image':('mask.png',mask.getvalue())},
                      data={'original_ref':json.dumps(dict(filename=image,type='input'))},timeout=15)
    assert reply.status_code==200,reply.status_code
    call('GET','/view?type=input&filename='+reply.json()['name'],download=tmp/'masked.png')
    with Image.open(tmp/'masked.png') as masked:
        assert masked.getpixel((0,0))==(255,0,0,77) and masked.text['comment']=='synthetic-marker'
    graph['1']=dict(class_type='LoadImage',inputs={'image':image})
    assert c.validate(graph).valid
    assert client.get(base+'/view',params=dict(type='input',filename=image),headers={'Range':'bytes=1-4'},timeout=10).content==sample_image()[1:5]
    second=c.submit(graph).wait(timeout=25,interval=.5)
    result=second.download_all(tmp/'out2')
    assert Image.open(result[0]).size==(12,5)
    with closing(pool._connect()) as db:
        rows=db.execute('SELECT status,worker_port,request_source FROM scheduler_jobs ORDER BY sequence').fetchall()
        print('scheduler',list(map(tuple,rows)),flush=True)
        assert len(rows)==2 and {r[1] for r in rows}=={8180,8181} and all(r[2]=='api' for r in rows)
    with requests.Session() as other:
        other.trust_env=False
        other.cert=str(tmp/'other'/'pair.pem')
        other.verify=str(pem)
        apply(other)
        reply=other.post(base+'/am/api/activate',headers={'X-AM-Install':'1'},timeout=10)
        other.headers['Authorization']='Bearer '+reply.json()['credential']
        assert other.get(base+'/am/api/me',timeout=10).status_code==200
        assert image not in other.get(base+'/am/api/uploads',timeout=10).json()
        assert other.get(base+'/view',params={'type':'input','filename':image},timeout=10).status_code>=400
        assert other.get(base+'/view',params=second.outputs()[0],timeout=10).status_code>=400
        assert other.get(base+'/am/api/requests/drop-response',timeout=10).status_code==404
        assert other.get(base+'/api/jobs/'+second.prompt_id,timeout=10).status_code>=400
        response=other.get(base+'/history/'+second.prompt_id,timeout=10)
        assert response.status_code==404 or response.json()=={}
        assert other.post(base+'/am/api/jobs/'+second.prompt_id+'/cancel',timeout=10).status_code==409
    from test_pool_calls import WAN
    movie={'20':dict(class_type=WAN,inputs=dict(prompt='synthetic'))}
    assert c.validate(movie).valid
    replay=c.submit(movie,'video-replay').wait(timeout=40,interval=.5)
    downloaded=replay.download_all(tmp/'video')
    rounds=[line.split() for line in (tmp/'rounds.log').read_text().splitlines()]
    print('worker rounds',rounds,flush=True)
    assert len((tmp/'exchange.log').read_text().splitlines())==1
    assert [(int(p),int(n)) for p,n,_ in rounds]==[(8182,0),(8180,1)]
    assert all((version=='old')==(int(p) in OLD) for p,_,version in rounds)
    assert len(downloaded)==1 and Path(downloaded[0]).read_bytes()==(tmp/'片段.mp4').read_bytes()
    assert '/employee-a/' in replay.outputs()[0]['subfolder']
    with requests.Session() as peer:
        peer.trust_env=False
        peer.cert=str(tmp/'other'/'pair.pem')
        peer.verify=str(pem)
        peer.headers.update(other.headers)
        assert peer.get(base+'/view',params=replay.outputs()[0],timeout=10).status_code==403
    from concurrent.futures import ThreadPoolExecutor
    def repeat(i):
        with requests.Session() as parallel:
            parallel.trust_env=False
            r=parallel.post(base+'/am/api/prompt',cert=client.cert,verify=client.verify,json=dict(prompt=graph),
                    headers={'Authorization':client.headers['Authorization'],'Idempotency-Key':'parallel'},timeout=45)
            assert r.status_code in (200,202),r.status_code
            return r.json().get('prompt_id')
    with ThreadPoolExecutor(100) as threads:
        tasks=[threads.submit(repeat,i) for i in range(100)]
        with requests.Session() as browser:
            browser.trust_env=False
            browser.cert=client.cert
            browser.verify=client.verify
            browser.headers.update(Origin=base,Cookie='trial=web')
            assert browser.get(base+'/api/object_info',timeout=30).ok
            assert browser.get(base+'/api/history/'+second.prompt_id,timeout=30).ok
            assert browser.get(base+'/api/view',params=second.outputs()[0],timeout=30).ok
            web_job=browser.post(base+'/api/prompt',json=dict(prompt=graph),timeout=30)
            assert web_job.status_code==200,web_job.status_code
        ids=[f.result() for f in tasks]
    from comfy_am import Job
    Job(c,web_job.json()['prompt_id']).wait(timeout=30,interval=.5)
    task=c.recover('parallel').wait(timeout=25,interval=.5)
    assert set(ids)-{None}=={task.prompt_id}
    with closing(pool._connect()) as db:
        assert dict(db.execute('select request_source,count(*) from scheduler_jobs group by request_source'))=={'api':4,'web':1}
    from monitor.store import SyncEngine
    from monitor.source import Source
    from monitor import employee_jobs
    source=Source(tmp/'scheduler.sqlite3')
    try:
        assert SyncEngine(source,index).tick()['ok']
        records=employee_jobs.find(index.path,'u')
        assert sum(r['detail_status']=='completed' for r in records)==4
        assert sum(r['hits'] for r in records)==99
        assert c.job(replay.prompt_id)['wait_round']==1
    finally:
        source.close()
    # Saturate the actual per-account queue with distinct requests, with dispatch gated only in this fixture.
    from tools.rolling_restart_idle import drain_workers
    ports=(8180,8181,8182)
    drain_workers(tmp/'scheduler.sqlite3',ports,True)
    try:
        assert c.capabilities()['inflight']==7
        waiting=[c.submit(graph,'queued-'+str(n)) for n in range(7)]
        try:
            c.submit(graph,'overflow')
            raise AssertionError('expected backpressure')
        except APIError as exc:
            assert exc.data['error']=='api_inflight_limit'
        with requests.Session() as web_user:
            web_user.trust_env=False
            web_user.cert=client.cert
            web_user.verify=client.verify
            web_user.headers.update(Origin=base,Cookie='trial=web')
            assert web_user.get(base+'/api/object_info',timeout=10).ok
            assert web_user.get(base+'/api/history/'+second.prompt_id,timeout=10).ok
            assert web_user.get(base+'/api/view',params=second.outputs()[0],timeout=10).ok
            spare=web_user.post(base+'/api/prompt',json=dict(prompt=graph),timeout=10)
            assert spare.status_code==200
            web_id=spare.json()['prompt_id']
            with auth.store.db(True) as db:
                write_policy(db,'',dict(maintenance_pause=True))
            assert web_user.get(base+'/am/maintenance',timeout=10).json()=={'paused':True}
            paused=web_user.post(base+'/api/prompt',json=dict(prompt=graph),timeout=10)
            assert paused.status_code==423 and paused.json()['error']['type']=='maintenance_paused'
            assert web_user.get(base+'/api/history/'+second.prompt_id,timeout=10).ok
            assert web_user.get(base+'/api/view',params=second.outputs()[0],timeout=10).ok
            assert not c.me()['submit']
            paused=client.post(base+'/am/api/prompt',headers={'Idempotency-Key':'maintenance'},json=dict(prompt=graph),timeout=10)
            assert paused.status_code==423 and paused.json()['error']=='maintenance_paused' and not paused.json()['retryable']
            assert client.get(base+'/am/api/requests/maintenance',timeout=10).status_code==404
            assert c.recover('queued-0').prompt_id==waiting[0].prompt_id
            assert Image.open(job.download_all(tmp/'while-paused')[0]).size==(64,48)
        for item in waiting:
            assert item.cancel()['state']=='cancelled'
            assert pool.get_job(item.prompt_id)['status']=='cancelled'
        assert pool.get_job(web_id)['status']=='queued'
        from deploy.pool_dispatch import cancel_queue
        assert not cancel_queue(pool)
    finally:
        drain_workers(tmp/'scheduler.sqlite3',ports,False)
    Job(c,web_id).wait(timeout=30,interval=.5)
    assert c.me()['maintenance']
    with auth.store.db(True) as db:
        write_policy(db,'',dict(maintenance_pause=False))
    assert c.me()['submit']
    print('PASS maintenance blocks Web + API, lookup and download preserved, accepted Web order delivered',flush=True)
    print('PASS 7 queued, next limited, Web slot available, 7 targeted cancellations, Web delivered',flush=True)
    restart_home()
    assert c.recover('drop-response').prompt_id==job.prompt_id
    assert Image.open(job.download_all(tmp/'restored')[0]).size==(64,48)
    assert Path(replay.download_all(tmp/'restored')[0]).read_bytes()==(tmp/'片段.mp4').read_bytes()
    assert len((tmp/'exchange.log').read_text().splitlines())==1
    with auth.store.db(True) as db:
        write_policy(db,'',dict(programmatic_api_enabled=False))
    assert client.get(base+'/am/api/me',timeout=10).json()['error']=='PROGRAMMATIC_API_DISABLED'
    with auth.store.db(True) as db:
        write_policy(db,'',dict(programmatic_api_enabled=True))
    assert c.me()['device_valid']
    with auth.store.db(True) as db:
        write_policy(db,'u',dict(employee_api=False))
        write_policy(db,'u',dict(employee_api=True))
    assert client.get(base+'/am/api/me',timeout=10).json()['error']=='api_key_revoked'
    print('PASS native account media, home process killed and restored, persisted history and bytes',flush=True)
    print('PASS 100 HTTPS submissions, one scheduler job, one synthetic exchange, real MP4 download',flush=True)
    print('PASS native CPU, shared dispatcher, raw media, disconnect, pause, download. paid_calls=0',flush=True)


def gateway(tmp,port,ready,drop,stable=None):
    if stable:
        sys.path.insert(0,str(stable))
    from types import SimpleNamespace
    import ssl
    import aiohttp
    from aiohttp.test_utils import TestServer
    from cryptography.fernet import Fernet
    from monitor import canvas_accounts,canvas_114,staff_114,pool_gateway
    for module in (canvas_114,staff_114,pool_gateway):
        assert Path(module.__file__).resolve().parents[1]==(stable or ROOT)
    from monitor.security import Store
    assert [n for _,n in socket.if_nameindex()]==['lo']
    tls=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.verify_mode=ssl.CERT_OPTIONAL
    tls.load_cert_chain(tmp/'pair.pem')
    tls.load_verify_locations(cafile=str(tmp/'ca.pem'))
    tls.load_verify_locations(cafile=str(tmp/'other-ca.pem'))
    auth=SimpleNamespace(store=Store(tmp/'users.json'),pickup=Fernet(Fernet.generate_key()))
    auth.store.initialize()
    auth.users_db=SimpleNamespace(get_user=lambda user_id:(user_id,dict(passkey_only=True,admin=False,
                                                      username={'u':'test','v':'other'}[user_id])))
    auth.context=lambda *args:staff_114.Staff.context(auth,*args)
    def web_session(ctx,cookies):
        if cookies.get('trial')!='web':
            raise staff_114.Denied('login_required',401)
        with auth.store.db() as db:
            uid=db.execute('SELECT uid FROM enrollments WHERE cert=?',(ctx['certificate'],)).fetchone()[0]
            return ('s' if uid=='u' else 'v'),uid,auth.store.policy(db,uid)
    auth.validate=web_session
    canvas_accounts.account=partial(canvas_accounts.account,path=tmp/'assign.sqlite3')
    session=canvas_114.worker_session
    home=str(tmp/'8181'/'editor.sock')
    canvas_114.worker_session=lambda path,workspace:session(home,workspace)
    queue=str(tmp/'queue.sock')
    if not stable or (stable/'monitor/employee_http.py').is_file():
        from monitor import employee_http
        employee_http.SOCKET=queue
    async def read(slot,job):
        assert slot==2
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=home),
                                         timeout=aiohttp.ClientTimeout(total=3)) as conn:
            async with conn.get('http://localhost/am114/job/'+job) as reply:
                data=await reply.json()
                assert data['id']==job
                return data
    async def enqueue(*args,**kw):
        accepted=await pool_gateway.enqueue(*args,path=queue,**kw)
        if accepted and drop:
            os._exit(72)  # scheduler committed, monitor has not received its acknowledgement
        return accepted
    async def serve():
        tracker=pool_gateway.PoolTracker(tmp/'monitor.sqlite3',auth,post=enqueue,read=read)
        if not stable and (tmp/'protected').exists():
            from monitor.employee_limits import Limits
            tracker.limits=Limits(str(tmp/'admission.sock'))
        app=staff_114.application(auth,f'127.0.0.1:{port}',['127.0.0.1/32'],'shared',slots=(2,),tracking=tracker)
        site=TestServer(app,port=port)
        await site.start_server(ssl=tls)
        ready.set()
        await asyncio.Event().wait()
    asyncio.run(serve())


async def trial(tmp,children,standby):
    from aiohttp import web
    from aiohttp.test_utils import unused_port
    from monitor import canvas_tracking
    from monitor.store import Store
    from test_api_keys import tls_pair
    from test_employee_api import staff
    from test_pool_dispatch import scheduler
    from deploy import pool_dispatch
    import pytest
    auth,_,otp=staff.__wrapped__(tmp,pytest.MonkeyPatch())
    _,_,pem,fp=tls_pair(tmp)
    (tmp/'other').mkdir()
    _,_,pem2,fp2=tls_pair(tmp/'other','second')
    (tmp/'other-ca.pem').write_bytes(pem2)
    ca=tmp/'ca.pem'
    ca.write_bytes(pem)
    with auth.store.db(True) as db:
        db.execute('UPDATE enrollments SET cert=? WHERE id=?',(fp,'a'))
    os.environ['AM114_VERIFIED_DEVICE_CERTS']=fp+' '+fp2
    with auth.store.db(True) as db:
        db.execute('UPDATE enrollments SET cert=? WHERE id=?',(fp2,'b'))
    index=Store(tmp/'monitor.sqlite3')
    canvas_tracking.install(index.path)
    pool=scheduler.SchedulerStore(tmp/'scheduler.sqlite3',resource_concurrency_limits={'api':2})
    pool_dispatch.PORTS=(8180,8181,8182)
    endpoints={p:(str(tmp/str(p)/'editor.sock'),os.getuid()) for p in pool_dispatch.PORTS}
    for _ in range(200):
        if all(Path(e[0]).exists() for e in endpoints.values()):
            break
        assert all(p.is_alive() for p in children)
        await asyncio.sleep(.2)
    app=pool_dispatch.application(pool,endpoints,os.getuid())
    app.cleanup_ctx.insert(0,attach_protection(pool_dispatch,scheduler,pool,tmp))
    runner=web.AppRunner(app,access_log=None)
    await runner.setup()
    queue=str(tmp/'queue.sock')
    await web.UnixSite(runner,queue).start()
    port=unused_port()
    host=f'127.0.0.1:{port}'
    child=None
    def launch(drop):
        nonlocal child
        context=multiprocessing.get_context('spawn')
        ready=context.Event()
        child=context.Process(target=gateway,args=(tmp,port,ready,drop))
        child.start()
        assert ready.wait(20) and child.is_alive()
    def restart():
        child.join(5)
        assert child.exitcode==72
        launch(False)
        print('PASS gateway process exit before HTTP reply, fresh gateway started',flush=True)
    def restart_home():
        home=children[1]
        home.kill()
        home.join(5)
        assert not home.is_alive()
        sock=Path(endpoints[8181][0])
        sock.unlink(missing_ok=True)
        standby.set()
        for _ in range(200):
            if sock.exists():
                return
            assert children[-1].is_alive()
            time.sleep(.1)
        raise TimeoutError('home restart')
    try:
        await asyncio.to_thread(launch,True)
        await asyncio.to_thread(exercise,tmp,'https://'+host,ca,auth,otp,pool,index,restart,restart_home)
    finally:
        if child and child.pid:
            child.terminate()
            child.join(5)
        await runner.cleanup()


if __name__=='__main__':
    protected = sys.argv[3:]==['--protected']
    OLD=set() if protected else {int(p) for p in sys.argv[3:]}
    assert OLD <= {8180,8182}
    assert [n for _,n in socket.if_nameindex()]==['lo'] and not os.environ.get('AM114_NATIVE_ACCOUNTS')
    sys.path.insert(0,str(Path(sys.argv[1]).resolve()))
    from comfy.cli_args import args
    args.cpu=args.disable_assets=args.cache_none=True
    import nodes,server,execution
    with tempfile.TemporaryDirectory(prefix='am-api-') as path:
        root=Path(path)
        if protected:
            (root/'protected').touch()
        from monitor.canvas_accounts import account
        registry={account(uid,path=root/'assign.sqlite3',slots=(2,))[1]:name
                  for uid,name in [('u','employee-a'),('v','employee-b')]}
        (root/'accounts.json').write_text(json.dumps(registry))
        ctx=multiprocessing.get_context('fork')
        standby=ctx.Event()
        children=[ctx.Process(target=worker,args=(root/str(p),p)) for p in (8180,8181,8182)]
        children.append(ctx.Process(target=worker,args=(root/'8181',8181,standby)))
        try:
            for child in children:
                child.start()
            asyncio.run(trial(root,children,standby))
        finally:
            for child in children:
                if child.pid:
                    child.terminate()
                    child.join(5)
