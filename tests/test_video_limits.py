import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import av
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer

spec = importlib.util.spec_from_file_location('video_limits', Path(__file__).parents[1] / 'utils/video_limits.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def clip(width=1024, rate=24):
    data = io.BytesIO()
    with av.open(data, 'w', format='mp4') as output:
        stream = output.add_stream('mpeg4', rate=rate)
        stream.width, stream.height = width, 64
        frame = av.VideoFrame(width, 64, 'yuv420p')
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        for packet in stream.encode(frame) + stream.encode():
            output.mux(packet)
    return data.getvalue()


class VideoTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.admin = False
        self.saved = []

        @web.middleware
        async def auth(request, handler):
            request['user_id'] = 'demo'
            return await handler(request)

        async def save(request):
            if 'upload' in request.path:
                self.saved.append((await request.post())['image'].file.read())
            return web.Response()

        app = web.Application(middlewares=[auth])
        mod.install_video_limits(app, lambda: self.root, lambda uid: self.admin)
        app.router.add_route('*', '/{tail:.*}', save)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_upload(self):
        async def upload(data, name='video.mp4'):
            form = FormData()
            form.add_field('image', data, filename=name, content_type='application/octet-stream')
            return (await self.client.post('/api/upload/image', data=form)).status
        good = clip()
        self.assertEqual(await upload(good), 200)
        self.assertEqual(await upload(clip(1026)), 422)
        self.assertEqual(await upload(clip(rate=30), 'demo.png'), 422)
        self.assertEqual(await upload(b'bad'), 422)
        self.assertEqual(await upload(b'other', 'image.png'), 200)
        self.assertEqual(self.saved, [good, b'other'])
        self.admin = True
        self.assertEqual(await upload(clip(rate=60)), 200)

    async def test_prompt_and_replacement(self):
        name = 'demo.mp4'
        path = self.root / name
        path.write_bytes(clip())
        for kind, key in mod.FIELDS.items():
            graph = {'7': {'class_type': kind, 'inputs': {key: name + ' [input]'}}}
            self.assertEqual((await self.client.post('/prompt', json={'prompt': graph})).status, 200)
        path.write_bytes(clip(rate=25))
        for kind, key in mod.FIELDS.items():
            graph = {'7': {'class_type': kind, 'inputs': {key: name}}}
            response = await self.client.post('/api/prompt', json={'prompt': graph})
            self.assertEqual(response.status, 422)
            self.assertEqual((await response.json())['error']['type'], 'video_limit_exceeded')
        self.admin = True
        self.assertEqual((await self.client.post('/prompt', json={'prompt': graph})).status, 200)

    async def test_asset_temp(self):
        path = self.root / 'temp.part'

        async def parse(request):
            return SimpleNamespace(tmp_path=path, file_client_name='video.mp4', provided_name=None, provided_mime_type=None)

        async def run(fn):
            return fn()

        routes = SimpleNamespace(parse_multipart_upload=parse, UploadError=ValueError, delete_temp_file_if_exists=Path.unlink)
        mod.guard_assets(routes, run)
        path.write_bytes(clip(1080))
        with self.assertRaises(ValueError):
            await routes.parse_multipart_upload({'am_check_video': True})
        self.assertFalse(path.exists())
        path.write_bytes(clip())
        await routes.parse_multipart_upload({'am_check_video': True})
        self.assertTrue(path.exists())
