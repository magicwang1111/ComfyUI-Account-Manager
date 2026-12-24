import importlib.util
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

spec = importlib.util.spec_from_file_location('inline_video', Path(__file__).parents[1] / 'utils/inline_video.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class GuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_direct_api_boundary_and_passthrough(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'input'
            root.mkdir()
            limit = mod.MAX_BASE64 * 3 // 4
            with (root / 'test.mp4').open('wb') as f:
                f.truncate(limit)
            graph = {'2': {'class_type': 'LoadVideo', 'inputs': {'file': 'test.mp4'}},
                     '3': {'class_type': 'ComfyUI-LLM Gemini', 'inputs': {'video': ['2', 0]}}}
            calls = []
            admins = set()

            @web.middleware
            async def identity(request, handler):
                request['user_id'] = 'demo'
                return await handler(request)

            async def queue(request):
                calls.append(await request.json())
                return web.json_response({})

            app = web.Application(middlewares=[identity, mod.inline_video_guard(lambda: root, admins.__contains__)])
            for route in ('/prompt', '/api/prompt'):
                app.router.add_post(route, queue)
            async with TestClient(TestServer(app)) as client:
                body = {'prompt': graph}
                self.assertEqual((await client.post('/prompt', json=body)).status, 200)
                with (root / 'test.mp4').open('ab') as f:
                    f.write(b'x')
                for route in ('/prompt', '/api/prompt'):
                    response = await client.post(route, json=body)
                    self.assertEqual(response.status, 413)
                    self.assertFalse((await response.json())['error']['extra_info']['queued'])
                self.assertEqual(len(calls), 1)
                spoofed = dict(body, admin=True, user_id='admin')
                self.assertEqual((await client.post('/prompt', json=spoofed)).status, 413)
                admins.add('demo')
                for route in ('/prompt', '/api/prompt'):
                    self.assertEqual((await client.post(route, json=body)).status, 200)
                self.assertEqual(len(calls), 3)
                admins.clear()
                self.assertEqual((await client.post('/api/prompt', json=body)).status, 413)
                graph['3']['class_type'] = 'Other'
                self.assertEqual((await client.post('/prompt', json=body)).status, 200)
                graph['3']['class_type'] = 'ComfyUI-LLM Gemini'
                graph['2']['inputs']['file'] = '../input/test.mp4'
                self.assertIsNone(mod.oversized_input(graph, lambda: root))
