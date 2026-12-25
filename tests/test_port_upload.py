"""Isolated real aiohttp applications; no model, production account or paid API."""
import asyncio
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
import hashlib
import json
import multiprocessing
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
import jwt

from resource_test_support import module

leases = module('utils.port_leases','utils/port_leases.py')
policy = module('utils.port_policy','utils/port_policy.py')
uploads = module('utils.upload_monitor','utils/upload_monitor.py')
auth_package = '_isolated_resource_plugin.utils.'
with patch.dict(sys.modules, {
    auth_package+'access_control': types.SimpleNamespace(AccessControl=object),
    auth_package+'logger': types.SimpleNamespace(Logger=object),
}):
    auth_module = module('utils.jwt_auth', 'utils/jwt_auth.py')


class Accounts:
    def __init__(self): self.users = {'a':{'username':'alice'}, 'b':{'username':'bob'}, 'root':{'username':'admin','admin':True}}
    def get_user(self, username='', user_id=''):
        if user_id: return (user_id,self.users[user_id]) if user_id in self.users else (None,{})
        return next(((k,v) for k,v in self.users.items() if v['username']==username),(None,{}))
    def load_users(self): return self.users
    def is_admin(self,user): return bool(self.users.get(user,{}).get('admin'))


SECRET = 'isolated-tests-only-secret-not-used-in-production'
def token(user='a', **claims): return jwt.encode({'id':user,'username':{'a':'alice','b':'bob','root':'admin'}[user],'exp':time.time()+3600,**claims},SECRET,algorithm='HS256')


def compete(path_port):
    path,port=path_port
    return leases.PortLeases(path,{'port_limit_mode':'enforce'}).check('process-user',port)['allowed']


def crash_server(root, ready):
    async def serve():
        app,_,_=make_app(root,8380,config={'port_limit_enabled':False})
        server=TestServer(app);await server.start_server()
        ready.put(str(server.make_url('')).rstrip('/'))
        await asyncio.Event().wait()
    asyncio.run(serve())


def make_app(root, port=8280, accounts=None, config=None):
    accounts = accounts or Accounts()
    store=leases.PortLeases(Path(root)/'leases.sqlite3', {'frontend_ports':[8280,8281,8282,8283], 'port_limit_mode':'enforce',**(config or {})})
    @web.middleware
    async def identity(request,handler):
        if request.path=='/am/admin/bridge': return await handler(request)
        value=request.headers.get('Authorization','').removeprefix('Bearer ') or request.cookies.get('jwt_token')
        try:
            claims=jwt.decode(value,SECRET,algorithms=['HS256'])
            uid=claims['id']
            if uid not in accounts.users: raise ValueError()
        except Exception: raise web.HTTPUnauthorized()
        request['user_id']=uid; request['user']=accounts.users[uid]['username']
        # Only signed test fixture service tokens, never a header-only exemption.
        if claims.get('test_service'): request['am_trusted_service']='test_verified_service'
        return await handler(request)
    ac=types.SimpleNamespace(sync_comfy_users=lambda:None,set_current_user_id=lambda *args:None)
    auth=auth_module.JWTAuth(accounts,ac,types.SimpleNamespace(error=lambda msg:None),SECRET)
    # Exercise actual JWT middleware; the fixture-only service context is appended
    # after real authentication and still requires a valid signed token.
    app=web.Application(client_max_size=1024**3+4096, middlewares=[auth.create_jwt_middleware(public=('/am/admin/bridge',)),identity])
    access=policy.PortPolicy(store,port,accounts,accounts.is_admin)
    access.install(app)
    monitor=uploads.UploadMonitor(Path(root)/'uploads',port,access)
    monitor.install(app)
    async def index(request): return web.Response(text='<html><script src="/scripts/full.js"></script>editor</html>',content_type='text/html')
    async def receive(request):
        if request.query.get('reject'): raise web.HTTPRequestEntityTooLarge(max_size=1,actual_size=2)
        digest=hashlib.sha256(); count=0
        if request.content_type=='multipart/form-data':
            post=await request.post()
            for value in post.values():
                if isinstance(value,web.FileField):
                    while data:=value.file.read(65536): digest.update(data); count+=len(data)
        else:
            async for data in request.content.iter_chunked(65536): digest.update(data); count+=len(data)
        if request.query.get('delay'): await asyncio.sleep(float(request.query['delay']))
        if request.query.get('fail'): raise OSError('simulated save failure')
        if request.query.get('timeout'): raise TimeoutError('simulated timeout')
        return web.json_response({'sha256':digest.hexdigest(),'bytes':count})
    async def result(request): return web.json_response({'owner':request['user_id']})
    async def ws(request):
        socket=web.WebSocketResponse(); await socket.prepare(request)
        async for message in socket:
            if message.type==aiohttp.WSMsgType.TEXT: await socket.send_str(message.data)
        return socket
    app.router.add_get('/',index)
    async def script(request): return web.Response(text='window.editorLoaded=true',content_type='application/javascript')
    app.router.add_get('/scripts/full.js',script)
    app.router.add_get('/ws',ws)
    app.router.add_get('/view',result)
    app.router.add_post('/prompt',result)
    for path in uploads.INGRESS:
        app.router.add_post(path,receive); app.router.add_post('/api'+path,receive)
    return app,access,monitor


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.now=1000.
        self.store=leases.PortLeases(Path(self.temp.name)/'lease.db',{'port_limit_mode':'enforce'},clock=lambda:self.now)
        self.store.initialize()

    def test_live_checks_do_not_compete_for_writer_or_hide_release(self):
        self.store.check('a', 8182)
        with self.store.connect(True):
            for _ in range(30):
                self.assertTrue(self.store.check('a', 8182)['allowed'])
        self.assertEqual(self.store.lock_stats['writes'], 2)
        self.now += 16
        self.assertTrue(self.store.check('a', 8182)['allowed'])
        self.assertEqual(self.store.lock_stats['writes'], 3)
        self.store.release('a', 8182, 'root')
        self.assertFalse(self.store.check('a', 8182)['allowed'])

    def test_same_port_tabs_workflows_devices_users_and_no_ip_key(self):
        for _ in range(30): self.assertTrue(self.store.check('a',8180)['allowed'])
        self.assertFalse(self.store.check('a',8181)['allowed'])
        self.assertTrue(self.store.check('b',8180)['allowed'])
        self.assertEqual(self.store.status('a',8180)['active_ports'],[8180])

    def test_atomic_parallel_admission_across_connections(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            values=list(pool.map(lambda p:self.store.check('a',p),range(8180,8184)))
        self.assertEqual(sum(r['allowed'] for r in values),1)

    def test_atomic_parallel_processes(self):
        with ProcessPoolExecutor(max_workers=4) as pool:
            allowed=list(pool.map(compete,[(str(self.store.path),p) for p in range(8180,8184)]))
        self.assertEqual(sum(allowed),1)

    def test_quota_zero_two_and_inherit(self):
        self.store.quota('a',2,'root')
        self.assertTrue(self.store.check('a',8180)['allowed']);self.assertTrue(self.store.check('a',8181)['allowed'])
        self.assertFalse(self.store.check('a',8182)['allowed'])
        self.store.quota('a',0,'root');self.assertTrue(self.store.check('a',8182)['allowed'])
        self.store.quota('a',None,'root');self.assertTrue(self.store.check('a',8180)['over_limit'])
        self.assertFalse(self.store.check('a',8183)['allowed'])

    def test_admin_role_transition(self):
        for p in range(8180,8184): self.assertTrue(self.store.check('a',p,True)['allowed'])
        self.assertTrue(self.store.check('a',8180,False)['over_limit'])
        self.store.release('a',8183,'root')
        self.assertFalse(self.store.check('a',8183,False)['allowed'])
        self.assertTrue(self.store.check('a',8183,True)['allowed'])

    def test_switch_atomic_and_old_page_cannot_reclaim(self):
        self.store.check('a',8180)
        self.assertTrue(self.store.check('a',8181,explicit=True,release=[8180])['allowed'])
        self.assertFalse(self.store.check('a',8180)['allowed'])
        self.store.release('a',8181,'a')
        self.assertEqual(self.store.check('a',8180)['error'],'PORT_LEASE_RELEASED')
        self.assertTrue(self.store.check('a',8180,explicit=True)['allowed'])

    def test_ttl_restart_sleep_and_cleanup_tombstone(self):
        self.store.check('a',8180);self.now+=301
        self.assertTrue(self.store.check('a',8181)['allowed'])
        self.assertEqual(self.store.cleanup('root'),1)
        self.store.release('a',8181,'root')
        self.assertEqual(self.store.check('a',8180)['error'],'PORT_LEASE_RELEASED')

    def test_observe_and_disable(self):
        self.store.configure({'port_limit_mode':'observe'},'root')
        self.store.check('a',8180)
        self.assertEqual(self.store.check('a',8181)['would_deny'],'ACTIVE_PORT_LIMIT_REACHED')
        self.store.configure({'port_limit_mode':'enforce'},'root')
        self.assertTrue(self.store.check('a',8181)['allowed'])
        self.assertFalse(self.store.check('a',8182)['allowed'])
        self.store.configure({'port_limit_enabled':False},'root')
        self.assertTrue(self.store.check('a',8182)['allowed'])

    def test_config_validation(self):
        for bad in ({'frontend_ports':[8180,8180]},{'port_limit_enabled':'yes'},{'unknown':1},{'port_lease_ttl_seconds':30}):
            with self.assertRaises(ValueError): self.store.configure(bad,'root')


class HTTPTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory();self.accounts=Accounts()
        self.clients=[];self.access=[];self.monitors=[]
        for port in (8280,8281):
            app,access,monitor=make_app(self.temp.name,port,self.accounts)
            client=TestClient(TestServer(app));await client.start_server()
            self.clients.append(client);self.access.append(access);self.monitors.append(monitor)
        self.headers={'Authorization':'Bearer '+token()}

    async def asyncTearDown(self):
        for c in self.clients: await c.close()
        self.temp.cleanup()

    async def test_shared_cookie_early_html_api_ws_and_results(self):
        for c in self.clients: c.session.cookie_jar.update_cookies({'jwt_token':token()})
        r=await self.clients[0].get('/');self.assertEqual(r.status,200)
        r=await self.clients[1].get('/');self.assertEqual(r.status,409)
        self.assertNotIn('/scripts/app.js',await r.text());self.assertNotIn('jwt_token',r.headers.get('Set-Cookie',''))
        r=await self.clients[1].get('/scripts/full.js');self.assertEqual(r.status,409)
        r=await self.clients[1].get('/ws',headers={'Upgrade':'websocket'});self.assertEqual(r.status,409)
        r=await self.clients[1].get('/view');self.assertEqual(r.status,200)
        r=await self.clients[0].get('/');self.assertEqual(r.status,200)

    async def test_admin_api_csrf_and_account_security(self):
        r=await self.clients[0].get('/am/admin',headers=self.headers);self.assertEqual(r.status,403)
        r=await self.clients[0].get('/am/uploads',headers=self.headers);self.assertEqual(r.status,403)
        root={'Authorization':'Bearer '+token('root')}
        r=await self.clients[0].post('/am/admin/config',headers=root,json={'action':'cleanup'});self.assertEqual(r.status,403)
        root['X-AM-Action']='1'
        r=await self.clients[0].post('/am/admin/config',headers=root,json={'action':'quota','user_id':'a','max_active_ports':2});self.assertEqual(r.status,200)
        self.assertEqual(self.access[1].store.status('a',8281)['max_active_ports'],2)
        root['Origin']='https://evil.example'
        r=await self.clients[0].post('/am/admin/config',headers=root,json={'action':'cleanup'});self.assertEqual(r.status,403)

    async def test_api_upload_admin_settings(self):
        url = '/am/admin/config'
        changes = {'api_upload_interval_seconds': 10, 'api_upload_max_concurrent': 2,
                   'api_upload_image_mb': 4, 'api_upload_video_mb': 12}
        body = {'action': 'configure', 'config': changes}
        root = {'Authorization': 'Bearer ' + token('root'), 'X-AM-Action': '1'}
        user = {**self.headers, 'X-AM-Action': '1'}
        self.assertEqual((await self.clients[0].post(url, headers=user, json=body)).status, 403)
        response = await self.clients[0].post(url, headers=root, json=body)
        self.assertEqual(response.status, 200)
        for key, value in changes.items():
            self.assertEqual((await response.json())['config'][key], value)
            self.assertEqual(self.access[1].store.config()[key], value)
        for interval, cap in [(0,1), (86401,1), (True,1), (1,0), (1,17), (1,1.5)]:
            body['config'] = {'api_upload_interval_seconds': interval, 'api_upload_max_concurrent': cap}
            self.assertEqual((await self.clients[0].post(url, headers=root, json=body)).status, 400)
        for setting in ({'api_upload_video_mb': 16}, {'api_upload_video_mb': 0}, {'api_upload_image_mb': -1}, {'api_upload_image_mb': 6}):
            body['config'] = setting
            self.assertEqual((await self.clients[0].post(url, headers=root, json=body)).status, 400)
        self.assertEqual(self.access[1].store.config()['api_upload_video_mb'], 12)
        self.assertEqual(self.access[1].store.config()['api_upload_max_concurrent'], 2)

    async def test_fake_internal_header_cannot_bypass_but_signed_task_can(self):
        await self.clients[0].get('/',headers=self.headers)
        r=await self.clients[1].post('/prompt',headers={**self.headers,'X-Internal':'true'},json={});self.assertEqual(r.status,409)
        r=await self.clients[1].post('/prompt',headers={'Authorization':'Bearer '+token(test_service=True)},json={});self.assertEqual(r.status,200)

    async def test_switch_release_heartbeat_and_no_cookie_clear(self):
        await self.clients[0].get('/',headers=self.headers)
        h={**self.headers,'X-AM-Action':'1'}
        r=await self.clients[1].post('/am/access',headers=h,json={'action':'switch','release_ports':[8280]});self.assertEqual(r.status,200)
        r=await self.clients[0].post('/am/access/heartbeat',headers=h,json={'page_id':'test'});self.assertEqual(r.status,409)
        self.assertNotIn('Set-Cookie',r.headers)

    async def test_database_failure_keeps_confirmed_and_admin(self):
        await self.clients[0].get('/',headers=self.headers)
        with patch.object(self.access[0].store,'check',side_effect=sqlite3.OperationalError('test')):
            self.assertEqual((await self.clients[0].get('/',headers=self.headers)).status,200)
            self.assertEqual((await self.clients[0].get('/',headers={'Authorization':'Bearer '+token('b')})).status,503)
            self.assertEqual((await self.clients[0].get('/',headers={'Authorization':'Bearer '+token('root')})).status,200)

    async def test_multipart_bytes_hash_alias_privacy_and_client_correlation(self):
        content=b'12345'*200_000
        form=aiohttp.FormData();form.add_field('image',content,filename='private-name.mp4',content_type='video/mp4')
        r=await self.clients[0].post('/api/upload/image',headers=self.headers,data=form)
        self.assertEqual(r.status,200);body=await r.json()
        self.assertEqual(body['sha256'],hashlib.sha256(content).hexdigest())
        row=self.monitors[0].completed[-1]
        self.assertEqual(row['file_bytes'],len(content));self.assertEqual(row['file_count'],1)
        self.assertGreater(row['body_bytes'],row['file_bytes']);self.assertNotIn('private-name',json.dumps(row))
        self.assertEqual(row['body_bytes'],row['expected_body_bytes'])
        self.assertEqual(row['files_complete'],1);self.assertIsNotNone(row['body_completed_at'])
        upload_id=r.headers['X-AM-Upload-ID']
        h={**self.headers,'X-AM-Action':'1'}
        r=await self.clients[0].post('/am/uploads/client',headers=h,json={'upload_id':upload_id,'total_ms':1200,'transport':'xhr'});self.assertEqual(r.status,200)
        h['Authorization']='Bearer '+token('b')
        r=await self.clients[0].post('/am/uploads/client',headers=h,json={'upload_id':upload_id,'total_ms':1200});self.assertEqual(r.status,404)
        await self.monitors[0].flush()
        r=await self.clients[1].get('/am/uploads',headers={'Authorization':'Bearer '+token('root')})
        report=await r.json();self.assertEqual(len(report['history']),1)
        self.assertNotIn('source_ip',json.dumps(report))

    async def test_binary_chunked_and_monitor_failure(self):
        content=b'x'*100_000
        async def body():
            for _ in range(10): yield content
        r=await self.clients[0].post('/upload/image',headers=self.headers,data=body())
        self.assertEqual(r.status,200)
        row=self.monitors[0].completed[-1];self.assertEqual(row['body_bytes'],1_000_000)
        self.assertIsNone(row['file_bytes']);self.assertIsNone(row['body_progress'])
        self.monitors[0].config['upload_monitor_enabled']=False
        r=await self.clients[0].post('/upload/image',headers=self.headers,data=content);self.assertEqual(r.status,200)
        self.assertNotIn('X-AM-Upload-ID',r.headers)

    async def test_service_upload_not_counted_and_reject_recorded(self):
        r=await self.clients[0].post('/upload/image',headers={'Authorization':'Bearer '+token(test_service=True)},data=b'ok')
        self.assertEqual(r.status,200);self.assertFalse(self.monitors[0].completed)
        r=await self.clients[0].post('/upload/image?reject=1',headers=self.headers,data=b'ok')
        self.assertEqual(r.status,413);self.assertFalse(self.monitors[0].completed[-1]['success'])

    async def test_processing_is_not_stalled(self):
        task=asyncio.create_task(self.clients[0].post('/upload/image?delay=0.3',headers=self.headers,data=b'hello'))
        await asyncio.sleep(.15)
        row=next(iter(self.monitors[0].active.values())).snapshot()
        self.assertEqual(row['stage'],'processing');self.assertFalse(row['stalled'])
        await task

    async def test_multiple_files_concurrent_requests_and_size_limits(self):
        async def send():
            form=aiohttp.FormData()
            for field in ('one','two'): form.add_field(field,b'a'*100_000,filename='same.mp3',content_type='audio/mpeg')
            r=await self.clients[0].post('/upload/mask',headers=self.headers,data=form)
            self.assertEqual(r.status,200)
        await asyncio.gather(send(),send(),send())
        self.assertEqual(len(self.monitors[0].completed),3)
        for r in self.monitors[0].completed:
            self.assertEqual(r['file_count'],2);self.assertEqual(r['file_bytes'],200_000)
        self.assertEqual(len({r['upload_id'] for r in self.monitors[0].completed}),3)

    async def test_cancel_ends_and_save_failure_timeout_are_separate(self):
        sent=asyncio.Event()
        async def body():
            yield b'a'*100_000
            sent.set()
            await asyncio.sleep(30)
        task=asyncio.create_task(self.clients[0].post('/upload/image',headers=self.headers,data=body()))
        await sent.wait()
        monitor=self.monitors[0]
        async def receiving():
            while not any(u.snapshot()['body_bytes'] for u in monitor.active.values()):
                await asyncio.sleep(.01)
        await asyncio.wait_for(receiving(),5)
        upload_id=next(iter(monitor.active))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        async def finished():
            while upload_id in monitor.active: await asyncio.sleep(.02)
        await asyncio.wait_for(finished(),5)
        await monitor.flush()
        rows,_=await asyncio.to_thread(monitor.store.query,time.time()-60,time.time())
        cancelled=next(r for r in rows if r['upload_id']==upload_id)
        self.assertIn(cancelled['error'],('cancelled','connection'))
        for query,error in [('fail','handler_failed'),('timeout','timeout')]:
            r=await self.clients[0].post('/upload/image?'+query+'=1',headers=self.headers,data=b'hello')
            self.assertEqual(r.status,504 if query=='timeout' else 500)
            self.assertEqual(self.monitors[0].completed[-1]['error'],error)

    async def test_monitor_callback_failure_does_not_fail_upload(self):
        with patch.object(uploads.Upload,'body',side_effect=RuntimeError('broken telemetry')):
            r=await self.clients[0].post('/upload/image',headers=self.headers,data=b'content')
            self.assertEqual(r.status,200)
            self.assertEqual((await r.json())['sha256'],hashlib.sha256(b'content').hexdigest())
        self.assertGreater(self.monitors[0].failures,0)

    async def test_real_jwt_refresh_and_dynamic_roles(self):
        await self.clients[0].get('/',headers=self.headers)
        refreshed={'Authorization':'Bearer '+token(exp=time.time()+7200)}
        self.assertEqual((await self.clients[0].get('/',headers=refreshed)).status,200)
        self.assertEqual((await self.clients[1].get('/',headers=refreshed)).status,409)
        self.accounts.users['a']['admin']=True
        self.assertEqual((await self.clients[1].get('/',headers=refreshed)).status,200)
        self.accounts.users['a']['admin']=False
        status=await self.clients[1].get('/am/access',headers=refreshed)
        self.assertTrue((await status.json())['over_limit'])
        invalid={'Authorization':'Bearer '+token(username='bob')}
        self.assertEqual((await self.clients[0].get('/',headers=invalid)).status,401)

    async def test_api_heartbeat_alias_and_native_assets_route(self):
        r=await self.clients[0].post('/api/am/access/heartbeat',headers=self.headers,json={'page_id':'abc'})
        self.assertEqual(r.status,200)
        form=aiohttp.FormData();form.add_field('file',b'abc',filename='test.wav',content_type='audio/wav')
        r=await self.clients[0].post('/api/assets',headers=self.headers,data=form)
        self.assertEqual(r.status,200);self.assertEqual(self.monitors[0].completed[-1]['file_bytes'],3)


class RateTests(unittest.TestCase):
    def test_upload_source_hints(self):
        for agent, expected in [('Mozilla/5.0 HeadlessChrome/123', 'headless_chrome'),
                                ('Mozilla/5.0 Chrome/123', 'browser_like'),
                                ('python-requests/2.3', 'python-requests'), ('custom', 'unknown')]:
            self.assertEqual(uploads.client_hint({'User-Agent': agent}), expected)

    def test_monotonic_windows_stall_and_short_files(self):
        now=[100.]
        request=make_mocked_request('POST','/upload/image');request['user_id']='a';request['user']='alice'
        upload=uploads.Upload(request,8280,leases.DEFAULTS,lambda:now[0])
        for _ in range(20):
            now[0]+=1;upload.body(1_000_000);upload.sample()
        self.assertAlmostEqual(upload.rate(5),1_000_000)
        now[0]+=6;self.assertEqual(upload.rate(5),0)
        now[0]+=10;upload.sample();self.assertTrue(upload.snapshot()['stalled'])
        upload.body_done=now[0];self.assertFalse(upload.snapshot()['stalled'])


class CrashTests(unittest.IsolatedAsyncioTestCase):
    async def test_killed_receiver_is_unknown_not_success(self):
        with tempfile.TemporaryDirectory(prefix='am-crash-test-') as root:
            ready=multiprocessing.Queue()
            process=multiprocessing.Process(target=crash_server,args=(root,ready))
            process.start()
            try:
                base=await asyncio.to_thread(ready.get,True,15)
                async def data():
                    yield b'x'*100_000
                    await asyncio.Event().wait()
                async with aiohttp.ClientSession() as client:
                    request=asyncio.create_task(client.post(base+'/upload/image',data=data(),headers={'Authorization':'Bearer '+token()}))
                    snapshot=Path(root)/'uploads/uploads-8380.json'
                    for _ in range(60):
                        await asyncio.sleep(.1)
                        if snapshot.exists() and json.loads(snapshot.read_text(encoding='utf-8'))['active']: break
                    else: self.fail('Active checkpoint not persisted')
                    process.terminate();await asyncio.to_thread(process.join,5)
                    with self.assertRaises((aiohttp.ClientError,asyncio.TimeoutError)):
                        await asyncio.wait_for(request,2)
                now=time.time()
                with patch.object(uploads.time,'time',return_value=now+20):
                    records,partial=uploads.UploadStore(Path(root)/'uploads',8380).query(now-60,now+20)
                self.assertFalse(partial);self.assertEqual(records[0]['stage'],'unknown_interrupted')
                self.assertIsNone(records[0]['success']);self.assertIsNone(records[0]['body_rate_5s'])
            finally:
                if process.is_alive(): process.terminate();await asyncio.to_thread(process.join,5)
                ready.close()


class UploadStoreTests(unittest.TestCase):
    def test_idle_keeper_retains_sidecars_without_blocking_checkpoint(self):
        with tempfile.TemporaryDirectory(prefix='am-upload-wal-') as directory:
            store=uploads.UploadStore(directory,8380)
            try:
                store.persist([],[],leases.DEFAULTS)
                path=Path(directory)/'uploads-8380.sqlite3'
                self.assertTrue(Path(str(path)+'-wal').exists())
                self.assertTrue(Path(str(path)+'-shm').exists())
                with closing(sqlite3.connect(path)) as db:
                    db.execute('CREATE TABLE test_writer(value INTEGER)')
                    db.commit()
                    self.assertEqual(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0],0)
                with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM uploads').fetchone()[0],0)
                self.assertFalse(store._keeper.in_transaction)
            finally: store.close()


if __name__=='__main__': unittest.main()
