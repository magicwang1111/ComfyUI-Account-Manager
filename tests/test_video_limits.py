import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import av
from aiohttp import FormData, web
from PIL import Image
from aiohttp.test_utils import TestClient, TestServer

spec = importlib.util.spec_from_file_location('video_limits', Path(__file__).parents[1] / 'utils/video_limits.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def image(width, height, fmt='PNG'):
    data = io.BytesIO()
    Image.new('RGB', (width, height)).save(data, fmt)
    return data.getvalue()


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
        self.media_limits = False
        self.saved = []

        @web.middleware
        async def auth(request, handler):
            request['user_id'] = 'demo'
            request['am_media_limits'] = self.media_limits
            return await handler(request)

        async def save(request):
            if 'upload' in request.path:
                self.saved.append((await request.post())['image'].file.read())
            return web.Response()

        app = web.Application(middlewares=[auth], client_max_size=20 * 1024**2)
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

    async def test_direct_media_limits(self):
        self.media_limits = {'image': 10 * 1024**2, 'video': 15 * 1024**2}

        async def send(data, name, path='/api/upload/image', mime='application/octet-stream'):
            form = FormData()
            form.add_field('image', data, filename=name, content_type=mime)
            return await self.client.post(path, data=form)

        for fmt in mod.IMAGE_FORMATS:
            with self.subTest(fmt=fmt):
                valid = image(256, 300, fmt)
                self.assertEqual((await send(valid, 'sample.' + fmt.lower())).status, 200)
                self.assertEqual(self.saved[-1], valid)
                invalid = await send(image(255, 300, fmt), 'sample.bin')
                self.assertEqual(invalid.status, 422)
                self.assertEqual((await invalid.json())['error']['type'], 'image_limit_exceeded')
        boundary = image(256, 5760)
        self.assertEqual((await send(boundary, 'limit.png')).status, 200)
        for path in ('/upload/image', '/api/upload/mask', '/upload/video'):
            self.assertEqual((await send(image(5761, 256), 'big.png', path)).status, 422)
        bad = await send(b'bad', 'bad.bin', mime='image/png')
        self.assertEqual((await bad.json())['error']['type'], 'invalid_image_metadata')
        self.assertEqual((await send(clip(1026), 'big.mp4')).status, 422)
        self.assertEqual((await send(clip(rate=25), 'video.bin')).status, 422)
        self.assertEqual(self.saved[-1], boundary)
        self.assertEqual((await send(clip(), 'valid.mp4')).status, 200)
        self.assertEqual((await send(b'other', 'audio.wav')).status, 200)
        self.media_limits = False
        self.assertEqual((await send(image(64, 64), 'mask.png', '/upload/mask')).status, 200)

    async def test_api_image_asset_cleanup(self):
        path = self.root / 'asset.part'

        async def parse(request):
            return SimpleNamespace(tmp_path=path, file_written=path.stat().st_size,
                                   file_client_name='asset.bin', provided_name='asset.png',
                                   provided_mime_type=None)

        async def run(fn):
            return fn()

        routes = SimpleNamespace(parse_multipart_upload=parse, UploadError=ValueError, delete_temp_file_if_exists=Path.unlink)
        mod.guard_assets(routes, run)
        request = {'am_check_video': True, 'am_media_limits': {'image': 1024**2, 'video': 1024**2}}
        path.write_bytes(image(255, 400))
        with self.assertRaisesRegex(ValueError, 'image_limit_exceeded'):
            await routes.parse_multipart_upload(request)
        self.assertFalse(path.exists())
        path.write_bytes(image(256, 400))
        await routes.parse_multipart_upload(request)
        self.assertTrue(path.exists())
        class SmallRequest(dict):
            client_max_size = 20

        with self.assertRaisesRegex(ValueError, 'upload_too_large'):
            await routes.parse_multipart_upload(SmallRequest(request))
        self.assertFalse(path.exists())

    async def test_api_byte_boundaries(self):
        self.media_limits = {'image': 1024**2, 'video': 15 * 1024**2}
        for kind, content in [('image', image(256, 256)), ('video', clip())]:
            limit = self.media_limits[kind]
            for extra in (0, 1):
                form = FormData()
                form.add_field('image', io.BytesIO(content.ljust(limit + extra, b'\0')), filename='file.bin',
                               content_type='application/octet-stream')
                response = await self.client.post('/upload/image', data=form)
                self.assertEqual(response.status, 413 if extra else 200)
                if extra:
                    error = (await response.json())['error']
                    self.assertEqual(error['type'], f'{kind}_too_large')
                    self.assertEqual(error['extra_info'], {'input_bytes': limit + 1, 'max_bytes': limit})
        self.assertEqual(len(self.saved), 2)
