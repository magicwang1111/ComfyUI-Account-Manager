import asyncio
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

spec = importlib.util.spec_from_file_location('web_grants', Path(__file__).parents[1] / 'utils/web_grants.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


spec = importlib.util.spec_from_file_location('leases', Path(__file__).parents[1] / 'utils/port_leases.py')
leases = importlib.util.module_from_spec(spec)
spec.loader.exec_module(leases)


spec = importlib.util.spec_from_file_location('video_limits', Path(__file__).parents[1] / 'utils/video_limits.py')
media = importlib.util.module_from_spec(spec)
spec.loader.exec_module(media)


class EditorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.now = 0
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = leases.PortLeases(Path(directory.name) / 'ports.db', clock=lambda: self.now)
        self.store.initialize()
        self.bearer = {'Authorization': 'Bearer test'}
        self.calls = []
        self.service = None
        self.user = 'demo'
        server = SimpleNamespace(sockets={})

        @web.middleware
        async def auth(request, handler):
            request['user_id'] = self.user
            request['am_trusted_service'] = self.service
            return await handler(request)

        async def socket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            sid = request.query['clientId']
            server.sockets[sid] = ws
            await ws.send_str('ready')
            await ws.receive()
            server.sockets.pop(sid)
            return ws

        async def sink(request):
            if request.method != 'GET':
                self.calls.append(request.path)
                self.source = mod.submission_source.get()
            return web.Response(text='ok')

        app = web.Application(middlewares=[auth])
        mod.install_web_grants(app, server, 8180, lambda uid: uid == 'admin', lambda: self.now,
                               upload_store=self.store)
        media.install_video_limits(app, lambda: directory.name, lambda uid: uid == 'admin')
        app.router.add_get('/ws', socket)
        app.router.add_route('*', '/{tail:.*}', sink)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.origin = str(self.client.make_url('/')).rstrip('/')
        self.client.session.cookie_jar.update_cookies({'jwt_token': 'session1'})
        self.headers = {'Origin': self.origin, 'X-AM-Client': 'tab', 'X-AM-Method': 'POST', 'X-AM-Path': '/prompt'}

    async def connect(self, sid='tab'):
        ws = await self.client.ws_connect('/ws?clientId=' + sid, origin=self.origin)
        self.assertEqual(await ws.receive_str(), 'ready')
        return ws

    async def issue(self, status=200, **changes):
        response = await self.client.post('/am/uploads/authorize', headers=self.headers | changes)
        self.assertEqual(response.status, status)
        if status == 200:
            return {'Origin': self.origin, 'X-AM-Web-Grant': (await response.json())['ticket']}

    async def test_direct(self):
        for path in mod.TARGETS:
            for prefix in ('', '/api'):
                for method in mod.METHODS:
                    r = await self.client.request(method, prefix + path, headers=self.headers)
                    self.assertEqual(r.status, 403)
        self.assertEqual(self.calls, [])
        self.assertEqual((await self.client.get('/prompt')).status, 200)
        self.user = 'admin'
        await self.issue(204)
        self.assertEqual((await self.client.post('/prompt')).status, 200)
        self.user = 'demo'
        for self.service in mod.TRUSTED:
            self.assertEqual((await self.client.post('/upload/image')).status, 200)

    async def test_submission_origin(self):
        await self.client.get('/')
        await self.connect()
        await self.client.post('/prompt',headers=await self.issue())
        self.assertEqual(self.source,'web')
        self.service='signed_internal'
        await self.client.post('/prompt')
        self.assertEqual(self.source,'internal')
        self.assertIsNone(mod.submission_source.get())

    async def test_admin_binding_requires_matching_session_and_live_socket(self):
        self.user='admin'
        await self.issue(204)
        await self.connect()
        await self.issue(204,Origin='https://unrelated.invalid')
        await self.issue(204,**{'X-AM-Client':'other'})
        self.client.session.cookie_jar.update_cookies({'jwt_token':'session2'})
        await self.issue(204)
        self.client.session.cookie_jar.update_cookies({'jwt_token':'session1'})
        ticket=await self.issue()
        self.assertEqual((await self.client.post('/prompt',headers=ticket)).status,200)
        self.assertEqual(self.source,'web')

    async def test_session(self):
        await self.issue(403)
        ws = await self.connect()
        await self.issue(403)
        await self.client.get('/')
        await self.issue(403, Origin='https://unrelated.invalid')
        await self.issue(403, Authorization='Bearer other')
        await self.issue(403, **{'X-AM-Client': 'other'})
        for change in ('expired', 'user', 'cookie', 'disconnected'):
            headers = await self.issue()
            if change == 'expired':
                self.now += mod.TTL
            elif change == 'user':
                self.user = 'second'
            elif change == 'cookie':
                self.client.session.cookie_jar.update_cookies({'jwt_token': 'session2'})
            else:
                await ws.close()
            self.assertEqual((await self.client.post('/prompt', headers=headers)).status, 403)
            self.user = 'demo'
            self.client.session.cookie_jar.update_cookies({'jwt_token': 'session1'})
        self.assertEqual(self.calls, [])

    async def test_tabs_and_replay(self):
        await self.client.get('/')
        await self.connect()
        await self.client.get('/')
        await self.connect('second')
        ticket = await self.issue()
        other = await self.issue(**{'X-AM-Client': 'second', 'X-AM-Path': '/upload/image'})
        self.assertEqual((await self.client.post('/api/upload/image', headers=other)).status, 200)
        responses = await asyncio.gather(*(self.client.post('/api/prompt', headers=ticket) for _ in range(2)))
        self.assertEqual(sorted(r.status for r in responses), [200, 403])
        self.assertEqual((await self.client.post('/assets', headers=await self.issue())).status, 403)
        self.assertEqual((await self.client.put('/prompt', headers=await self.issue())).status, 403)
        self.assertEqual(len(self.calls), 2)

    async def test_api_cooldown_and_grants(self):
        async def upload(path='/upload/image', headers=self.bearer):
            return await self.client.post(path, headers=headers)

        self.assertEqual((await upload('/api/prompt')).status, 403)
        self.assertEqual((await upload(headers=self.bearer | {'X-AM-Web-Grant': 'invalid'})).status, 403)
        self.assertEqual((await upload()).status, 200)
        self.now = 10.2
        response = await self.client.put('/api/assets', headers={'Authorization': 'Bearer another'})
        self.assertEqual(response.status, 429)
        self.assertEqual(response.headers['Retry-After'], '50')
        await self.client.get('/')
        await self.connect()
        ticket = await self.issue(**{'X-AM-Path': '/upload/image'})
        self.assertEqual((await upload(headers=ticket)).status, 200)
        self.user = 'other'
        self.assertEqual((await upload()).status, 200)
        self.user = 'demo'
        self.now = 59.99
        self.assertEqual((await upload('/upload/mask')).status, 429)
        self.now = 60
        self.assertEqual((await upload('/api/upload/video')).status, 200)

    async def test_api_burst(self):
        responses = await asyncio.gather(*(self.client.post('/upload/image', headers=self.bearer)
                                           for _ in range(20)))
        self.assertEqual(sorted(r.status for r in responses), [200] + [429] * 19)
        self.assertEqual(self.calls, ['/upload/image'])

    async def test_slow_upload_and_failure_across_workers(self):
        other = leases.PortLeases(self.store.path, clock=lambda: self.now)
        request = {'user_id': 'demo'}

        async def ok(request):
            return web.Response()

        async def slow(request):
            self.now = 61
            blocked = await mod.api_upload(request, ok, other)
            self.assertEqual(blocked.status, 429)
            raise web.HTTPBadRequest()

        with self.assertRaises(web.HTTPBadRequest):
            await mod.api_upload(request, slow, self.store)
        self.assertEqual((await mod.api_upload(request, ok, other)).status, 200)
        self.now = 121
        with self.assertRaises(web.HTTPBadRequest):
            await mod.api_upload(request, self.fail_upload, self.store)
        self.assertEqual((await mod.api_upload(request, ok, other)).headers['Retry-After'], '60')

    async def fail_upload(self, request):
        raise web.HTTPBadRequest()

    async def test_adjust_limits_with_active_uploads(self):
        other = leases.PortLeases(self.store.path, clock=lambda: self.now)
        first, _, limits = self.store.reserve_api_upload('demo')
        self.assertEqual(limits, {'image': 3 * 1024**2, 'video': 15 * 1024**2})
        self.addCleanup(first.release)
        other.configure({'api_upload_interval_seconds': 3, 'api_upload_max_concurrent': 2,
                         'api_upload_video_mb': 9, 'api_upload_image_mb': 4}, 'admin')
        self.now = 2
        self.assertEqual(self.store.reserve_api_upload('demo'), (None, 1, None))
        self.now = 3
        second, _, limits = other.reserve_api_upload('demo')
        self.assertEqual(limits, {'image': 4 * 1024**2, 'video': 9 * 1024**2})
        self.addCleanup(second.release)
        self.now = 6
        self.assertEqual(self.store.reserve_api_upload('demo'), (None, 0, None))
        first.release()
        other.configure({'api_upload_max_concurrent': 1}, 'admin')
        self.assertEqual(self.store.reserve_api_upload('demo'), (None, 0, None))
        second.release()
        self.assertEqual((await self.client.post('/upload/image', headers=self.bearer)).status, 200)

    async def test_direct_media_rejection_counts_toward_cooldown(self):
        form = FormData()
        form.add_field('image', b'bad image', filename='test.png', content_type='image/png')
        response = await self.client.post('/api/upload/image', data=form, headers=self.bearer)
        self.assertEqual(response.status, 422)
        self.assertEqual((await response.json())['error']['type'], 'invalid_image_metadata')
        retry = await self.client.post('/upload/image', headers=self.bearer)
        self.assertEqual(retry.status, 429)
        self.assertEqual(retry.headers['Retry-After'], '60')
        self.assertEqual(self.calls, [])

    async def test_editor_media_limits(self):
        limits = await self.client.get('/am/uploads/limits')
        self.assertEqual(await limits.json(), {'image': 3 * 1024**2, 'video': 15 * 1024**2})
        await self.client.get('/')
        await self.connect()
        headers = await self.issue(**{'X-AM-Path': '/upload/image'})
        form = FormData()
        form.add_field('image', b'bad image', filename='bad.png', content_type='image/png')
        response = await self.client.post('/upload/image', data=form, headers=headers)
        self.assertEqual(response.status, 422)
        self.assertEqual((await self.client.post('/upload/image', headers=self.bearer)).status, 200)
