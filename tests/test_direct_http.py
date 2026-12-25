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
            return web.json_response({'direct':bool(request.get('am_direct'))})

        app = web.Application(middlewares=[auth], client_max_size=32*1024**2)
        grants.install_web_grants(app, types.SimpleNamespace(sockets={}), 8180, lambda u:u=='admin',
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
        await self.client.get('/',cookies={'jwt_token':'demo'})
        r=await self.client.get('/view',cookies={'jwt_token':'demo'})
        self.assertEqual(await r.read(),self.file.read_bytes())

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
