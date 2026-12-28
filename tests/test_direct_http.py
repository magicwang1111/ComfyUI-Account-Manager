import importlib
import io
import sys
import types
from pathlib import Path
from unittest import IsolatedAsyncioTestCase

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

import test_direct_gate

pkg = types.ModuleType('direct_tests')
pkg.__path__ = [str(Path(__file__).parents[1]/'utils')]
sys.modules[pkg.__name__] = pkg
http = importlib.import_module('direct_tests.direct_http')
grants = importlib.import_module('direct_tests.web_grants')
media = importlib.import_module('direct_tests.video_limits')


class ClientTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        test_direct_gate.SharedGate.setUp(self)
        self.g.configure('admin','',{'isolate':0})
        self.file = self.g.root/'data.bin'
        self.file.write_bytes(bytes(range(256))*512)

        @web.middleware
        async def auth(request, handler):
            request['user_id'] = request.headers.get('User','owner')
            return await handler(request)

        async def result(request):
            return web.FileResponse(self.file)

        async def echo(request):
            self.channel = request.get('am_source')
            self.submission = grants.submission_source.get()
            if request.path=='/prompt':
                return web.json_response({'prompt_id':'accepted-id'})
            return web.json_response({'direct':bool(request.get('am_direct'))})

        app = web.Application(middlewares=[auth], client_max_size=32*1024**2)
        routes = web.RouteTableDef()
        @routes.post('/prompt')
        async def native(request):
            self.submission = grants.submission_source.get()
            self.owner = grants.direct_owner.get()
            if self.owner:
                self.g.scheduler.enqueue((1, 'submitted', (await request.json())['prompt'], {}, [], {}),
                                         self.owner, 8180, request_source=self.submission, direct_owner=self.owner)
            return web.json_response({'prompt_id': 'submitted'})
        self.server = types.SimpleNamespace(sockets={}, routes=routes)
        async def socket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            self.server.sockets['editor'] = ws
            await ws.send_str('ready')
            await ws.receive()
            return ws
        app.router.add_get('/ws', socket)
        app.router.add_post('/account_manager/delivery-retry/test', echo)
        grants.install_web_grants(app, self.server, 8180, lambda u:u=='admin', editor_secret='test-server',
                                  upload_store=self.store, direct=http.DirectHTTP(self.g))
        media.install_video_limits(app, lambda:self.g.root, lambda u:u=='admin')
        app.router.add_get('/view', result)
        app.router.add_get('/api/jobs', echo)
        app.router.add_get('/', echo)
        app.router.add_post('/api/upload/image', echo)
        app.router.add_post('/prompt', echo)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.headers = {'Authorization':'Bearer demo'}

    async def test_dedicated_prompt(self):
        from test_scheduler_store import SchedulerStore
        self.g.scheduler = scheduler = SchedulerStore(str(self.g.root/'jobs.db'))
        scheduler.resource_gate = self.g
        post = self.client.post
        url = '/am/api/prompt'
        data = {'prompt': {'1': {'class_type':'Test','inputs':{}}}}
        for user in ('owner','admin'):
            res = await post(url, json=data, headers=dict(self.headers, User=user))
            self.assertEqual(res.status,403)
            self.assertEqual((await res.json())['error'],'api_prompt_paused')
        self.assertIsNone(scheduler.get_job('submitted'))
        self.g.configure('admin','',{'prompt_enabled':1})
        self.assertEqual((await post(url, json=data)).status, 403)
        self.g.configure('admin','owner',{'prompt':0})
        res = await post(url, json=data, headers=self.headers)
        self.assertEqual((await res.json())['error'], 'api_permission_denied')
        hdr = dict(self.headers, User='allowed', **{'User-Agent':'curl/8 demo-private','X-Forwarded-For':'203.0.113.2'})
        self.assertEqual((await post('/prompt', json=data, headers=hdr)).status, 403)
        self.assertEqual((await post(url, json=dict(data,front=True), headers=dict(hdr,User='bad'))).status,400)
        res = await post(url, json=data, headers=hdr)
        self.assertEqual(res.status,200,await res.text())
        audit = self.g.overview()['prompts'][0]
        self.assertEqual((audit['peer'],audit['client'],audit['nodes'],audit['prompt_id']),
                         ('127.0.0.1','curl',1,'submitted'))
        self.assertNotIn('demo-private',str(audit))
        self.assertEqual(self.owner,'allowed')
        self.assertEqual(scheduler.get_job('submitted')['request_source'],'api')
        self.assertIsNone(grants.direct_owner.get())
        self.assertEqual((await post(url, json=data, headers=hdr)).status,429)
        self.assertEqual((await post(url, json=data, headers=dict(hdr,User='admin'))).status,200)
        self.assertIsNone(self.owner)
        self.assertEqual(self.submission,'api')

    async def test_source_requires_clear_channel(self):
        for headers in (self.headers,{},dict(self.headers,Cookie='am_editor_8180=expired')):
            await self.client.get('/api/jobs',headers=headers)
        self.assertEqual(self.g.sources.snapshot(self.now,[])['counts'],{'api':1,'unknown':2})

    async def test_admin_browser_renews_binding_and_skips_limits(self):
        self.g.configure('admin','',{'enabled':0})
        self.g.configure('admin','admin',{'web_max':1})
        origin=str(self.client.make_url('/')).rstrip('/')
        headers={'User':'admin','Origin':origin}
        self.client.session.cookie_jar.update_cookies({'jwt_token':'demo','am_editor_8180':'expired'})
        async with self.client.ws_connect('/ws',origin=origin,headers={'User':'admin'}) as ws:
            await ws.receive_str()
            for path in ('/prompt','/upload/image','/upload/image'):
                auth=await self.client.post('/am/uploads/authorize',headers={**headers,
                    'X-AM-Method':'POST','X-AM-Path':path,'X-AM-Client':'editor'})
                self.assertEqual(auth.status,200)
                grant=(await auth.json())['ticket']
                response=await self.client.post('/api'+path if path!='/prompt' else path,
                    headers={**headers,'X-AM-Web-Grant':grant})
                self.assertEqual(response.status,200)
                self.assertEqual((self.channel,self.submission),('web','web'))
        self.assertEqual(self.g.sources.snapshot(self.now,[])['counts'],{'web':3})
        self.assertEqual(self.g.overview()['web_activity']['admin']['tasks'],1)
        self.assertFalse(self.g.overview()['denials'])

    async def test_admin_direct_exempt_but_observed(self):
        self.g.configure('admin','',{'enabled':0})
        headers={'User':'admin',**self.headers}
        for path in ('/prompt','/api/upload/image','/account_manager/delivery-retry/test'):
            response=await self.client.post(path,headers=headers)
            self.assertEqual(response.status,200)
            self.assertEqual(self.channel,'api')
            if path=='/prompt':
                self.assertEqual(self.submission,'api')
        self.assertEqual((await self.client.get('/api/jobs',headers=headers)).status,200)
        self.assertEqual((await self.client.post('/prompt',headers={'User':'admin'})).status,200)
        self.assertEqual(self.channel,'unknown')
        sample=self.g.sources.snapshot(self.now,[dict(task='accepted-id',owner='admin')])
        self.assertEqual(sample['counts'],{'api':4,'unknown':1})
        self.assertFalse(sample['web_jobs'])
        self.assertFalse(self.g.overview()['denials'])

    async def test_range_and_download(self):
        for headers, status, block in [({'Range':'bytes=2-10'},206,slice(2,11)), ({},200,slice(None))]:
            response = await self.client.get('/view',headers=headers)
            self.assertEqual(response.status,status)
            self.assertEqual(await response.read(), self.file.read_bytes()[block])
            import asyncio
            await asyncio.sleep(.03)

    async def test_upload(self):
        for count, width, expected in [(1,256,200),(2,256,422),(1,100,422)]:
            data=io.BytesIO()
            Image.new('RGB',(width,300)).save(data,format='PNG')
            form=FormData()
            for i in range(count):
                form.add_field('image',data.getvalue(),filename='sample.png')
            response=await self.client.post('/api/upload/image',data=form,headers={**self.headers,'User':str((count,width))})
            self.assertEqual(response.status,expected,await response.text())
        response=await self.client.post('/prompt',headers=self.headers)
        self.assertEqual(response.status,403)

    async def test_reads(self):
        self.assertEqual((await self.client.get('/api/jobs')).status,400)
        self.assertEqual((await self.client.get('/api/jobs?limit=20')).status,200)
        response=await self.client.get('/api/jobs?limit=20')
        self.assertEqual(response.status,429)
        self.assertEqual(response.headers['Retry-After'],'15')
        await self.client.get('/',cookies={'jwt_token':'demo'})
        response=await self.client.get('/api/jobs',cookies={'jwt_token':'demo'})
        self.assertEqual(await response.json(),{'direct':False})

    async def test_body_and_preview(self):
        async def chunked():
            yield b'unknown size'
        response=await self.client.post('/api/upload/image',data=chunked(),headers=self.headers)
        self.assertEqual(response.status,411)
        response=await self.client.get('/view?preview=png')
        self.assertEqual((await response.json())['error'],'api_preview_disabled')
        response=await self.client.get('/view?preview=png',headers={'User':'admin'})
        self.assertEqual(response.status,200)
        await response.read()

    async def test_io_stops_direct_but_not_web(self):
        self.gates[1].observe_io(31,self.g.config,self.now)
        r=await self.client.get('/view',headers=self.headers)
        self.assertEqual(r.status,503)
        self.assertEqual((await r.json())['error'],'api_disk_io_busy')
        self.assertEqual(r.headers['Retry-After'],'120')
        info=self.g.overview()['denials'][0]['metrics']['diagnosis']
        self.assertEqual(info['route'],'GET /view')
        self.assertEqual(info['kind'],'download')
        self.assertIn('Bearer',info['source'])
        await self.client.get('/',cookies={'jwt_token':'demo'})
        r=await self.client.get('/view',cookies={'jwt_token':'demo'})
        self.assertEqual(await r.read(),self.file.read_bytes())

    async def test_editor_survives_restart_and_pressure(self):
        # A page loaded on another instance of the same port keeps its binding.
        @web.middleware
        async def auth(request, handler):
            request['user_id']='owner'
            return await handler(request)
        async def page(request):
            return web.Response(text='ok')
        app=web.Application(middlewares=[auth])
        grants.install_web_grants(app, self.server, 8180, lambda _:False, editor_secret='test-server')
        app.router.add_get('/',page)
        async with TestClient(TestServer(app)) as previous:
            response=await previous.get('/',cookies={'jwt_token':'demo'})
            cookie=response.cookies['am_editor_8180'].value
        self.client.session.cookie_jar.update_cookies({'jwt_token':'demo','am_editor_8180':cookie})
        self.gates[1].observe_io(98,self.g.config,self.now)
        self.g.metrics={}
        for _ in range(3):
            r=await self.client.get('/api/jobs')
            self.assertEqual(await r.json(),{'direct':False})
        r=await self.client.post('/account_manager/delivery-retry/test')
        self.assertEqual(await r.json(),{'direct':False})
        origin=str(self.client.make_url('/')).rstrip('/')
        async with self.client.ws_connect('/ws',origin=origin) as ws:
            await ws.receive_str()
            grant=await self.client.post('/am/uploads/authorize',headers={'Origin':origin,
                'X-AM-Method':'POST','X-AM-Client':'editor','X-AM-Path':'/prompt'})
            job=await self.client.post('/prompt',headers={'Origin':origin,
                'X-AM-Web-Grant':(await grant.json())['ticket']})
            self.assertEqual(job.status,200)
            ticket=await self.client.post('/am/uploads/authorize',headers={'Origin':origin,
                'X-AM-Method':'POST','X-AM-Client':'editor','X-AM-Path':'/upload/image'})
            image=io.BytesIO()
            Image.new('RGB',(256,256)).save(image,format='PNG')
            data=FormData();data.add_field('image',image.getvalue(),filename='test.png')
            r=await self.client.post('/api/upload/image',data=data,headers={'Origin':origin,
                'X-AM-Web-Grant':(await ticket.json())['ticket']})
            self.assertEqual(await r.json(),{'direct':False})
        self.assertEqual(self.g.overview()['denials'],[])
        self.assertEqual(self.g.overview()['web_activity']['owner'],{'reads':3,'tasks':1})
        self.assertEqual(self.g.overview()['web_usage'][0]['recent'],1)
        self.assertEqual(self.g.sources.snapshot(self.now,[])['counts'],{'web':6})

    async def test_pause_download_until_recovery(self):
        import asyncio
        from unittest.mock import AsyncMock
        writer=AsyncMock()
        self.g.io_blocked='api_disk_io_busy'
        sender=http.PacedWriter(writer,1024**2,self.g,'test')
        task=asyncio.create_task(sender.write(b'test'))
        await asyncio.sleep(.05)
        writer.write.assert_not_called()
        self.g.io_blocked=None
        await asyncio.wait_for(task,2)
        writer.write.assert_awaited_once_with(b'test')

    async def test_upload_stop_during_reception(self):
        from unittest.mock import patch
        form=FormData()
        form.add_field('type','input')
        form.add_field('image',b'x'*300000,filename='sample.png')
        with patch.object(self.g,'transfer_stop',side_effect=[None,None,'api_disk_io_busy']):
            r=await self.client.post('/api/upload/image',data=form,headers=self.headers)
            self.assertEqual(r.status,503,await r.text())
            self.assertEqual((await r.json())['error'],'api_disk_io_busy')
