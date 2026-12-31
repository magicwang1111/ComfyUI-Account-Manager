from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import time

from cryptography.fernet import Fernet
from multidict import CIMultiDict
import pyotp
import pytest

from monitor.security import Denied, Store, employee as api
from monitor.security.admin import write_policy, report


@pytest.fixture
def staff(tmp_path,monkeypatch):
    monkeypatch.setenv('AM114_VERIFIED_DEVICE_CERTS','a'*64+' '+'b'*64)
    store = Store(tmp_path/'users.json')
    store.provision()
    store.initialize()
    user = dict(username='test', admin=False, passkey_only=True)
    auth = SimpleNamespace(store=store, users_db=SimpleNamespace(get_user=lambda user_id: (user_id,user if user_id=='u' else dict(user,username='other'))),
                           pickup=Fernet(Fernet.generate_key()), user=user)
    otp = pyotp.TOTP(pyotp.random_base32())
    with store.db(True) as db:
        db.execute("INSERT INTO sessions VALUES('s','u','test',0,'','127.0.0.1','443',0,0,?,0)", (time.time()+3600,))
        db.execute("INSERT INTO factors VALUES('u',?,1,1,0)", (store.seal('u',otp.secret),))
        db.execute("INSERT INTO factors VALUES('v',?,1,1,0)", (store.seal('v',otp.secret),))
        db.execute("INSERT INTO sessions VALUES('v','v','other',0,'','127.0.0.1','443',0,0,?,0)", (time.time()+3600,))
        write_policy(db, 'v', dict(employee_api=True, program=True))
        for cert in ('a','b'):
            db.execute("INSERT INTO enrollments(id,uid,username,cert,state) VALUES(?,?,?,?, 'active')",
                       (cert,'u' if cert=='a' else 'v','test' if cert=='a' else 'other',cert*64))
            db.execute('INSERT INTO device_requests(id,expires) VALUES(?,?)',(cert,time.time()+600))
        write_policy(db, '', dict(programmatic_api_enabled=True, employee_submit=True))
        write_policy(db, 'u', dict(employee_api=True, program=True))
    ctx = dict(peer='127.0.0.1',ip='127.0.0.1',certificate='a'*64,secure=True,port=443)
    return auth, ctx, otp


def activate(auth, ctx, otp):
    api.portal(auth, ctx, 's', 'u', 'apply', otp.now())
    token = api.pickup(auth,ctx)['credential']
    assert api.pickup(auth,ctx)['credential']==token
    headers = CIMultiDict(Authorization='Bearer '+token)
    assert api.authorize(auth,ctx,headers,'me')[0]['eligible']
    with pytest.raises(Denied):
        api.pickup(auth,ctx)
    return headers


def test_employee_asset_and_certificate_are_distinct(staff):
    auth,ctx,otp=staff
    with auth.store.db(True) as db:
        db.execute("UPDATE enrollments SET asset='MAC-ABCDEF1234' WHERE id='a'")
    status=api.portal(auth,ctx,'s','u')
    headers=activate(auth,ctx,otp)
    identity=api.authorize(auth,ctx,headers,'me')[0]
    with auth.store.db() as db:
        row,=api.report(db)
    for item in (status,identity,row):
        assert item['asset']=='MAC-ABCDEF1234' and item['device']=='a'*12
        assert ctx['certificate'] not in str(item)


def test_portable_download_is_bound_to_the_web_session_and_device(staff):
    auth,ctx,otp=staff
    def download(source=ctx, sid='s'):
        return api.portal(auth,source,sid,'u','mac_download')
    with pytest.raises(Denied):
        download()
    api.portal(auth,ctx,'s','u','apply',otp.now())
    assert download()=={'allowed':True}
    with pytest.raises(Denied,match='login_required'):
        download(sid='v')
    with pytest.raises(Denied,match='api_ip_denied'):
        download(dict(ctx,ip='127.0.0.2',peer='127.0.0.2'))
    with pytest.raises(Denied):
        download(dict(ctx,certificate='b'*64))
    activate(*staff)
    assert download()=={'allowed':True}
    api.portal(auth,ctx,'s','u','revoke')
    with pytest.raises(Denied):
        download()


def test_no_manual_download(staff):
    auth,ctx,otp=staff
    with pytest.raises(Denied):
        api.bootstrap(auth,ctx)
    api.portal(auth,ctx,'s','u','apply',otp.now())
    assert api.bootstrap(auth,ctx)[0]=='u'
    with pytest.raises(Denied,match='api_ip_denied'):
        api.bootstrap(auth,dict(ctx,ip='127.0.0.2',peer='127.0.0.2'))
    with pytest.raises(Denied,match='api_device_denied'):
        api.bootstrap(auth,dict(ctx,certificate='b'*64))
    with auth.store.db(True) as db:
        write_policy(db,'',dict(programmatic_api_enabled=False))
    with pytest.raises(Denied,match='PROGRAMMATIC_API_DISABLED'):
        api.bootstrap(auth,ctx)
    with auth.store.db(True) as db:
        write_policy(db,'',dict(programmatic_api_enabled=True))
    activate(*staff)
    assert api.bootstrap(auth,ctx)[0]=='u'
    api.portal(auth,ctx,'s','u','revoke')
    with pytest.raises(Denied):
        api.bootstrap(auth,ctx)


def test_employee_error_messages():
    import json
    from monitor import employee_http as http
    detail=dict(type='required_input_missing',extra_info=dict(input_name='image'),message='private details')
    result=http.native_errors({'node_errors':{'12':dict(errors=[detail])}},{'12':dict(class_type='LoadImage')})
    assert result['12']['errors']==[dict(type='required_input_missing',input='image',message='缺少必填输入。')]
    assert '绑定的 IP 不一致' in json.loads(http.error('api_ip_denied',403).body)['message']
    assert '图片尺寸' in json.loads(http.error('image_dimensions',400).body)['message']
    assert 'Mac 免安装版' in json.loads(http.error('mac_unavailable',503).body)['message']


def test_lifecycle(staff):
    auth,ctx,otp = staff
    with auth.store.db(True) as db:
        write_policy(db,'u',dict(employee_api=False))
    with pytest.raises(Denied,match='ineligible'):
        api.portal(auth,ctx,'s','u','apply',otp.now())
    with auth.store.db(True) as db:
        write_policy(db,'u',dict(employee_api=True))
    for code in ('','12345'):
        assert api.portal(auth,ctx,'s','u','apply',code)['error']=='invalid_otp'
    with auth.store.db() as db:
        assert not api.current(db,'u') and db.execute('select failures from cooling').fetchone()[0]==2
    with ThreadPoolExecutor(8) as pool:
        assert all(x=={'state':'pending'} for x in pool.map(lambda _:api.portal(auth,ctx,'s','u','apply',otp.now()),range(20)))
    headers = activate(*staff)
    assert headers['Authorization'][7:] not in str(report(auth.store,{}))
    with auth.store.db(True) as db:
        assert db.execute('select count(*) from employee_grants').fetchone()[0]==1
        assert not db.execute('select 1 from api_keys').fetchone()
        db.execute('delete from sessions')
        db.execute('update employee_grants set issued=1')
        write_policy(db,'',dict(pause_api_submit=True))
    auth.store.initialize()
    assert api.authorize(auth,ctx,headers,'history')[0]['submit'] is False
    with pytest.raises(Denied,match='paused'):
        api.authorize(auth,ctx,headers,'submit')
    auth.user['disabled']=True
    with pytest.raises(Denied,match='restricted'):
        api.authorize(auth,ctx,headers,'me')
    auth.user['disabled']=False
    with auth.store.db(True) as db:
        write_policy(db,'u',dict(employee_api=False))
        write_policy(db,'u',dict(employee_api=True))
    with pytest.raises(Denied,match='revoked'):
        api.authorize(auth,ctx,headers,'me')


def test_binding(staff):
    auth,ctx,otp = staff
    headers = activate(*staff)
    moved = dict(ctx,peer='127.0.0.2',ip='127.0.0.2')
    for scope in ('me','upload','history','submit','view','nodes'):
        with pytest.raises(Denied,match='ip_denied'):
            api.authorize(auth,moved,headers,scope)
        for invalid in (dict(ctx,peer=None),dict(ctx,certificate=''),dict(ctx,certificate='b'*64)):
            with pytest.raises(Denied):
                api.authorize(auth,invalid,headers,scope)
    assert api.authorize(auth,ctx,headers,'me')
    api.portal(auth,ctx,'s','u','revoke')
    with pytest.raises(Denied,match='ip_denied'):
        api.portal(auth,moved,'s','u','apply',otp.now())
    assert api.portal(auth,ctx,'s','u','apply',otp.now())['error']=='invalid_otp'
    with auth.store.db(True) as db:
        api.revoke(db,'u',reset=True)
    with pytest.raises(Denied,match='revoked'):
        api.authorize(auth,ctx,headers,'me')


@pytest.mark.asyncio
async def test_maintenance_at_reservation(staff,tmp_path):
    from contextlib import closing
    from monitor import canvas_tracking, pool_gateway
    from monitor.store import Store as Index
    auth,ctx,_ = staff
    headers = activate(*staff)
    index=Index(tmp_path/'monitor.sqlite3')
    canvas_tracking.install(index.path)
    tracker=pool_gateway.PoolTracker(index.path,auth)
    assert api.authorize(auth,ctx,headers,'submit',preview=True)
    with auth.store.db(True) as db:
        with pytest.raises(ValueError,match='scope'):
            write_policy(db,'u',dict(maintenance_pause=False))
        write_policy(db,'u',dict(web_submit=True))
        write_policy(db,'',dict(maintenance_pause=True))
    with pytest.raises(Denied,match='maintenance_paused'):
        api.authorize(auth,ctx,headers,'submit',reserve=lambda *a:pytest.fail('reserved'))
    with pytest.raises(Denied,match='maintenance_paused'):
        await tracker.submit({},'u',1,lambda:pytest.fail('sent'))
    with closing(index.connect()) as db:
        assert not db.execute('SELECT 1 FROM canvas_pending').fetchone()
    for scope in ('history','view','nodes','me'):
        assert not api.authorize(auth,ctx,headers,scope)[0]['submit']
    with auth.store.db(True) as db:
        write_policy(db,'',dict(pause_api_submit=True))
        write_policy(db,'',dict(maintenance_pause=False))
    with pytest.raises(Denied,match='api_prompt_paused'):
        api.authorize(auth,ctx,headers,'submit')


def test_registration_revoked(staff):
    auth,ctx,_ = staff
    headers = activate(*staff)
    with auth.store.db(True) as db:
        db.execute("UPDATE enrollments SET state='reset' WHERE id='a'")
        assert api.current(db,'u') is None
    with pytest.raises(Denied):
        api.authorize(auth,ctx,headers,'me')


@pytest.mark.asyncio
async def test_reservation_and_recovery(tmp_path):
    from contextlib import closing
    from monitor import employee_jobs as jobs, pool_gateway, canvas_tracking
    from monitor.store import Store as Index
    from deploy import pool_dispatch
    from test_pool_dispatch import scheduler
    path = Index(tmp_path/'monitor.sqlite3').path
    canvas_tracking.install(path)
    pool = scheduler.SchedulerStore(tmp_path/'scheduler.sqlite3')
    ident = dict(uid='alice',key='tag',device='device')
    sends = []
    async def post(job, uid, slot, exempt, source):
        pool_dispatch.admit(pool, job, uid, slot, exempt, source)
        sends.append(job)
        if len(sends)==1:
            raise TimeoutError
        return True
    async def read(slot, job):
        return {'status':'queued'}
    def tracker():
        return pool_gateway.PoolTracker(path, None, post=post, read=read)
    t = tracker()
    def issue(i):
        return jobs.reserve(path,ident,2,'run.1',{'prompt':{'1':True}},1)
    with ThreadPoolExecutor(24) as threads:
        result = list(threads.map(issue,range(100)))
    job = result[0][0]
    assert len({r[0] for r in result})==1 and sum(r[1] for r in result)==1
    with pytest.raises(Denied,match='conflict'):
        jobs.reserve(path,ident,2,'run.1',{},1)
    with pytest.raises(Denied,match='limit'):
        jobs.reserve(path,ident,2,'run.2',{},1)
    assert jobs.lookup(path,'alice','run.1')['state']=='processing'
    with pytest.raises(Denied,match='not_found'):
        jobs.lookup(path,'bob','run.1')
    t.update(job, {'status':'missing'}, time.time())
    assert jobs.lookup(path,'alice','run.1')['state']=='processing'
    await t.transfer(job,'alice',2,True)
    with closing(jobs.connect(path)) as db, db:
        db.execute('UPDATE canvas_pending SET due=0')
    await tracker().poll()
    await tracker().poll()
    assert sends==[job,job] and jobs.lookup(path,'alice','run.1')['prompt_id']==job
    assert jobs.find(path,'alice')[0]['hits']==99
    assert jobs.totals(path)['hits']==99
    with closing(pool._connect()) as db:
        assert db.execute('SELECT count(*) FROM scheduler_jobs').fetchone()[0]==1
        db.execute('CREATE TABLE employee_cancel(job TEXT PRIMARY KEY,port INTEGER)')
    assert pool.get_job(job)['request_source']=='api'
    assert pool_dispatch.cancel_fresh(pool,job,'bob') is None
    assert pool_dispatch.cancel_fresh(pool,job,'alice')==8181
    assert pool.get_job(job)['status']=='cancelled'
    with closing(pool._connect()) as db:
        db.execute("UPDATE scheduler_jobs SET status='queued',wait_round=1")
    assert not pool_dispatch.cancel_fresh(pool,job,'alice')
    assert jobs.reserve(path,ident,2,'run.2',{'prompt':{'1':True}},2)[0]!=job


def test_definitions_and_static_validation():
    from monitor.employee_nodes import catalog,validate
    info={'Custom Movie':dict(input={'required':{'mode':[['a','b']], 'width':['INT',{'min':1,'max':64}]},
          'optional':{'api_key':['STRING',{'default':'sensitive-marker'}]}},output=['IMAGE'],description='/private/path'),
          'PreviewImage':dict(input={'required':{'images':['IMAGE']}},output_node=True)}
    data,v=catalog(info)
    assert 'sensitive-marker' not in str(data) and '/private' not in str(data)
    assert list(catalog(info,query='movie',brief=True)[0])==['Custom Movie']
    graph={'1':dict(class_type='Custom Movie',inputs={'mode':'a','width':32}),
           '2':dict(class_type='PreviewImage',inputs={'images':['1',0]})}
    assert validate(dict(prompt=graph),data)['valid']
    info['Custom Movie']['input']['required']['mode'][0].remove('a')
    assert v!=catalog(info)[1]
    for value,code in [({'mode':'z','width':4},'invalid_enum'),({'mode':'b'},'missing_input'),
                       ({'width':'x','mode':'b'},'invalid_type'),({'mode':'a','width':123},'out_of_range')]:
        graph['1']['inputs']=value
        assert code in [e['code'] for e in validate(dict(prompt=graph),data)['errors']]
    graph['1']['class_type']='missing'
    assert 'unknown_node' in str(validate(dict(prompt=graph),data))


@pytest.mark.asyncio
async def test_https_identity(staff,tmp_path,monkeypatch):
    import hashlib
    import ssl
    import aiohttp
    from aiohttp.test_utils import TestServer,unused_port
    from monitor.staff_114 import application,Staff
    from monitor.pool_gateway import PoolTracker
    from monitor.store import Store as Index
    from monitor.canvas_tracking import install
    from test_api_keys import tls_pair
    auth,ctx,otp=staff
    tls,client,pem,fp=tls_pair(tmp_path)
    (tmp_path/'other').mkdir()
    _,other,pem2,fp2=tls_pair(tmp_path/'other','alternative')
    tls.load_verify_locations(cadata=pem2.decode())
    other.load_verify_locations(cadata=pem.decode())
    with auth.store.db(True) as db:
        db.execute('UPDATE enrollments SET cert=? WHERE id="a"',(fp,))
        db.execute('UPDATE enrollments SET cert=? WHERE id="b"',(fp2,))
    monkeypatch.setenv('AM114_VERIFIED_DEVICE_CERTS',fp+' '+fp2)
    ctx['certificate']=fp
    auth.context=lambda *args:Staff.context(auth,*args)
    path=Index(tmp_path/'monitor.sqlite3').path
    install(path)
    port=unused_port()
    host=f'127.0.0.1:{port}'
    site=TestServer(application(auth,host,['127.0.0.0/8'],'shared',tracking=PoolTracker(path,auth)),port=port)
    await site.start_server(ssl=tls)
    base='https://'+host
    try:
        api.portal(auth,ctx,'s','u','apply',otp.now())
        async with aiohttp.ClientSession() as session:
            r=await session.post(base+'/am/api/activate',ssl=client,headers={'X-AM-Install':'1'})
            assert r.status==200
            token=(await r.json())['credential']
            headers={'Authorization':'Bearer '+token,'X-Forwarded-For':'127.0.0.2'}
            r=await session.get(base+'/am/api/me',ssl=client,headers=headers)
            assert r.status==200 and (await r.json())['ip']=='127.0.0.1'
            second=dict(ctx,certificate=fp2)
            api.portal(auth,second,'v','v','apply',otp.now())
            separate={'Authorization':'Bearer '+api.pickup(auth,second)['credential']}
            assert (await session.get(base+'/am/api/me',ssl=other,headers=separate)).status==200
            for cert in (other,ssl.create_default_context(cadata=pem.decode())):
                denied=await session.get(base+'/am/api/me',ssl=cert,headers=headers)
                assert denied.status==403 and (await denied.json())['error']=='api_device_denied'
            for route in ('/prompt','/api/prompt','/interrupt','/queue','/api/security'):
                assert (await session.post(base+route,ssl=client,headers=headers)).status==403
            assert (await session.get(base+'/am/api/me',ssl=client,headers=dict(headers,Cookie='test=1'))).status==403
        # Pause between authenticating the TLS request and accepting the last byte.
        import asyncio
        from monitor import canvas_accounts, employee_jobs
        monkeypatch.setattr(canvas_accounts,'account',lambda uid,slots:(1,'c'*32))
        ready=asyncio.Event()
        loop=asyncio.get_running_loop()
        authorize=api.authorize
        def observe(*args,**kw):
            result=authorize(*args,**kw)
            if kw.get('preview'):
                loop.call_soon_threadsafe(ready.set)
            return result
        monkeypatch.setattr(api,'authorize',observe)
        reader,writer=await asyncio.open_connection('127.0.0.1',port,ssl=client)
        body=b'{"prompt":{}}'
        writer.write(('POST /am/api/prompt HTTP/1.1\r\nHost: '+host+'\r\nAuthorization: Bearer '+token+
                      '\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: '+
                      str(len(body))+'\r\n\r\n').encode()+body[:-1])
        await asyncio.wait_for(ready.wait(),5)
        with auth.store.db(True) as db:
            write_policy(db,'',dict(pause_api_submit=True))
        writer.write(body[-1:])
        reply=await asyncio.wait_for(reader.read(),5)
        writer.close()
        await writer.wait_closed()
        assert reply.startswith(b'HTTP/1.1 403') and b'api_prompt_paused' in reply
        assert employee_jobs.find(path)==[]
        with auth.store.db(True) as db:
            write_policy(db,'',dict(pause_api_submit=False))
        async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(local_addr=('127.0.0.2',0))) as moved:
            headers['X-Forwarded-For']='127.0.0.1'
            from monitor.employee_http import GET,POST
            job='00000000-0000-4000-8000-000000000000'
            routes=[('GET',s) for s in GET]+[('POST',s) for s in POST]+[
                ('GET','/object_info/EmptyImage'),('GET','/history/'+job),('GET','/api/jobs/'+job),
                ('GET','/am/api/requests/recover'),('POST','/am/api/jobs/'+job+'/cancel')]
            headers.update({'X-Real-IP':'127.0.0.1','Forwarded':'for=127.0.0.1','X-AM-Peer':'127.0.0.1'})
            for method,route in routes:
                r=await moved.request(method,base+route,ssl=client,headers=headers)
                assert r.status==403 and (await r.json())['error']=='api_ip_denied'
            assert employee_jobs.find(path)==[]
            with auth.store.db() as db:
                assert api.current(db,'u')['ip']=='127.0.0.1'
        # Retain the pool's validated batch diagnostics all the way to the employee HTTPS response.
        from contextlib import closing
        from aiohttp import web
        from deploy.pool_dispatch import diagnostics
        from monitor import canvas_114
        from monitor.source import Source
        job,_=employee_jobs.reserve(path,dict(uid='u',key='tag',device='tag'),1,'batch-size',{},1)
        async def failed(request,*args,**kwargs):
            assert request.path=='/api/jobs/'+job
            return web.json_response(dict(status='failed',id=job))
        monkeypatch.setattr(canvas_114,'dispatch',failed)
        async with aiohttp.ClientSession() as session:
            for count,w,h,suggestion in [(8,1920,2562,'6 张以内'),(2,5000,5000,'请降低图片分辨率。')]:
                details=dict(count=count,width=w,height=h,channels=3,actual=(count*w*h*12+1023)//1024,limit=384*1024)
                receipt=dict(node_id='3',node_type='ComfyUI-Seedream 5.5',error_code='tensorlimit',details=details)
                row=dict(sequence=1,prompt_id=job,owner_id='u',status='failed',submitted_at=time.time(),
                         request_source='api',ingress_port=443,diagnostic_error=diagnostics(job,receipt))
                Source(path).diagnose_rows([row])
                with closing(employee_jobs.connect(path)) as db,db:
                    Index.upsert(db,[row],time.time())
                r=await session.get(base+'/api/jobs/'+job,ssl=client,headers=headers)
                assert r.status==200
                item=await r.json()
                assert item['error_code']=='tensorlimit' and item['request_id']=='batch-size'
                assert f'{w}×{h}' in item['summary'] and suggestion in item['suggestion']
                assert not item['reconciliation_required'] and not employee_jobs.find(path,'v',job=job)
        assert token not in str(report(auth.store,{}))
    finally:
        await site.close()


def test_fail_closed_and_mfa_reset(staff,monkeypatch):
    from monitor.security import api_keys
    from monitor.security.source import address
    auth,ctx,otp=staff
    assert str(address('::ffff:127.0.0.1'))=='127.0.0.1'
    assert str(address('2001:db8::01'))=='2001:db8::1'
    with monkeypatch.context() as m:
        m.delenv('AM114_VERIFIED_DEVICE_CERTS')
        with pytest.raises(Denied,match='unverified'):
            api.portal(auth,ctx,'s','u','apply',otp.now())
    headers=activate(*staff)
    with monkeypatch.context() as m:
        m.delenv('AM114_VERIFIED_DEVICE_CERTS')
        with pytest.raises(Denied,match='unverified'):
            api.authorize(auth,ctx,headers,'me')
    with auth.store.db(True) as db:
        api_keys.revoke_all(db,'u')
        assert not api.current(db,'u')
        db.execute("INSERT INTO api_keys(id,uid,device,label,state) VALUES('k','legacy','d','old','active')")
        write_policy(db,'legacy',dict(program=False))
        assert db.execute("SELECT state FROM api_keys WHERE id='k'").fetchone()[0]=='active'
        write_policy(db,'legacy',dict(employee_api=True,program=True))
        assert db.execute("SELECT state FROM api_keys WHERE id='k'").fetchone()[0]=='revoked'
    with pytest.raises(Denied,match='revoked'):
        api.authorize(auth,ctx,headers,'me')


def test_interrupted_reservation(tmp_path):
    from monitor import employee_jobs as jobs, pool_gateway, canvas_tracking
    from monitor.store import Store
    path=Store(tmp_path/'index').path
    canvas_tracking.install(path)
    tracker=pool_gateway.PoolTracker(path,None)
    identity=dict(uid='u',key='tag',device='tag')
    def reserve(rid):
        return jobs.reserve(path,identity,1,rid,{},1)
    with pytest.raises(Denied,match='invalid_request_id'):
        reserve('am_live_placeholder')
    job,_=reserve('interrupted')
    tracker.update(job,{'status':'missing'},time.time()-86401)
    tracker.update(job,{'status':'missing'},time.time())
    assert jobs.lookup(path,'u','interrupted')['state']=='reconciliation_required'
    assert reserve('interrupted')==(job,False)
    next_job,_=reserve('next')
    tracker.update(next_job,{'status':'queued'},time.time())
    assert jobs.lookup(path,'u','next')['prompt_id']==next_job


@pytest.mark.asyncio
async def test_rejected_queue_recovery(tmp_path):
    from monitor import employee_jobs as jobs, pool_gateway, canvas_tracking
    from monitor.store import Store
    from aiohttp import web
    path=Store(tmp_path/'index').path
    canvas_tracking.install(path)
    tracker=pool_gateway.PoolTracker(path,None)
    identity=dict(uid='u',key='tag',device='tag')
    job,_=jobs.reserve(path,identity,1,'full',{},1)
    async def full():
        return web.json_response({},status=429)
    await tracker.submit({'employee_reservation':job},'u',1,full)
    assert jobs.lookup(path,'u','full')['state']=='queue_full'
    assert jobs.reserve(path,identity,1,'full',{},1)==(job,False)
    assert jobs.reserve(path,identity,1,'other',{},1)[1]
    for code in ('arkcreate','arkpoll','persist','unconfirmed','received','timeout','result'):
        assert jobs.reconciliation('failed',code)
    assert not jobs.reconciliation('failed','localparam')


@pytest.mark.asyncio
async def test_workspace_definition_cache(monkeypatch):
    import asyncio
    from monitor import employee_http as http
    reads=[]
    async def load(sock,workspace):
        reads.append(workspace)
        return [workspace,len(reads)]
    monkeypatch.setattr(http,'definition',load)
    cache=http.Definitions()
    assert await asyncio.gather(*(cache.get('s','a') for _ in range(10)))==[['a',1]]*10
    assert await cache.get('s','b')==['b',2]
    assert await cache.get('s','a',True)==['a',3]
    cache.invalidate('s','a')
    assert await cache.get('s','a')==['a',4]


def test_gateway_restart_before_activation(staff):
    auth,ctx,otp=staff
    assert api.portal(auth,ctx,'s','u','apply',otp.now())['state']=='pending'
    token=api.pickup(auth,ctx)['credential']
    auth.pickup=Fernet(Fernet.generate_key())
    assert api.portal(auth,ctx,'s','u')['state']=='expired'
    with pytest.raises(Denied,match='activation_expired'):
        api.pickup(auth,ctx)
    assert api.portal(auth,ctx,'s','u','apply','')['error']=='invalid_otp'
    headers=CIMultiDict(Authorization='Bearer '+token)
    assert api.authorize(auth,ctx,headers,'me')[0]['eligible']
    assert api.portal(auth,ctx,'s','u')['state']=='active'


@pytest.mark.parametrize('elapsed',[301,3601,7199,7200,7201])
def test_two_hour_initialization(staff,monkeypatch,elapsed):
    auth,ctx,otp=staff
    with auth.store.db(True) as db:
        db.execute('UPDATE device_requests SET expires=?',(time.time()+86400,))
    api.portal(auth,ctx,'s','u','apply',otp.now())
    status=api.portal(auth,ctx,'s','u')
    assert status['pickup_until']==status['issued']+7200
    token=api.pickup(auth,ctx)['credential']
    headers=CIMultiDict(Authorization='Bearer '+token)
    # No browser session is required to finish a previously approved pickup.
    with auth.store.db(True) as db:
        db.execute('DELETE FROM sessions')
    monkeypatch.setattr(api,'time',SimpleNamespace(time=lambda:status['issued']+elapsed))
    if elapsed>=7200:
        with pytest.raises(Denied,match='activation_expired'):
            api.bootstrap(auth,ctx)
        with pytest.raises(Denied,match='activation_expired'):
            api.pickup(auth,ctx)
        with pytest.raises(Denied,match='activation_expired'):
            api.authorize(auth,ctx,headers,'me')
    else:
        assert api.pickup(auth,ctx)['credential']==token
        assert api.authorize(auth,ctx,headers,'me')
        monkeypatch.setattr(api,'time',SimpleNamespace(time=lambda:status['issued']+86401))
        assert api.authorize(auth,ctx,headers,'history')


def test_device_check_before_otp_and_persistent_restart(staff, tmp_path, monkeypatch):
    from monitor.staff_114 import pickup_cipher
    auth, ctx, otp = staff
    monkeypatch.setenv('AM114_PERSIST_PICKUP','1')
    monkeypatch.setenv('CREDENTIALS_DIRECTORY',str(tmp_path))
    with pytest.raises(FileNotFoundError):
        pickup_cipher()
    (tmp_path/'employee-pickup.key').write_bytes(Fernet.generate_key())
    auth.pickup = pickup_cipher()
    # Keep the device and browser valid beyond the two-hour pickup boundary.
    with auth.store.db(True) as db:
        db.execute('UPDATE device_requests SET expires=?',(time.time()+9000,))
        db.execute('UPDATE sessions SET until=?',(time.time()+9000,))
    assert api.check_device(auth,ctx)[0]=='u'
    with auth.store.db() as db:
        assert not db.execute('SELECT 1 FROM employee_grants').fetchone()
        assert not db.execute('SELECT 1 FROM employee_binding').fetchone()
    api.portal(auth,ctx,'s','u','apply',otp.now())
    issued = api.portal(auth,ctx,'s','u')['issued']
    auth.pickup = pickup_cipher()
    assert api.portal(auth,ctx,'s','u')['state']=='pending'
    with pytest.raises(Denied,match='api_ip_denied'):
        api.check_device(auth,dict(ctx,peer='127.0.0.2',ip='127.0.0.2'))
    original=api.pickup(auth,ctx)['credential']
    auth.pickup=pickup_cipher()
    assert original==api.pickup(auth,ctx)['credential'] and api.portal(auth,ctx,'s','u')['issued']==issued
    with monkeypatch.context() as clock:
        clock.setattr(time,'time',lambda:issued+7200)
        assert api.portal(auth,ctx,'s','u')['state']=='expired'
        with pytest.raises(Denied,match='activation_expired'):
            api.pickup(auth,ctx)
    auth.user['disabled']=True
    with pytest.raises(Denied,match='account_restricted'):
        api.check_device(auth,ctx)
