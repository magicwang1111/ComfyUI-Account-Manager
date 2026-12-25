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

    def test_per_request_budget_and_repeated_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for filename, size in [('a.png', 1024**2 + 1), ('v.mp4', 10 * 1024**2)]:
                with (root / filename).open('wb') as f:
                    f.truncate(size)
            graph = {
                '1': {'class_type': 'LoadImage', 'inputs': {'image': 'a.png [input]'}},
                '2': {'class_type': 'LoadVideo', 'inputs': {'file': 'v.mp4'}},
                '3': {'class_type': 'BatchImagesNode', 'inputs': {'images.image1': ['1', 0], 'images.image2': ['1', 0]}},
                '4': {'class_type': 'ComfyUI-LLM Gemini', 'inputs': {'video': ['2', 0], 'image': ['1', 0]}},
                '5': {'class_type': 'ComfyUI-LLM Gemini', 'inputs': {'video': ['2', 0]}},
            }
            self.assertIsNone(mod.oversized_input(graph, lambda: root))
            graph['4']['inputs']['image'] = ['3', 0]
            hit = mod.oversized_input(graph, lambda: root)
            self.assertEqual((hit['node_id'], hit['image_count'], hit['video_count']), ('4', 2, 1))
            self.assertEqual(hit['base64_bytes'], 4 * ((10 * 1024**2 + 2) // 3 + 2 * ((1024**2 + 3) // 3)))
            graph['4']['class_type'] = 'ComfyUI-LLM Qwen Bailian'
            self.assertIsNone(mod.oversized_input(graph, lambda: root))
            graph['4']['inputs']['user_prompt'] = 'x' * mod.MAX_BASE64
            self.assertIsNotNone(mod.oversized_input(graph, lambda: root))
