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
    async def test_missing_image_before_queue(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        registry = {'PreviewImage': SimpleNamespace(OUTPUT_NODE=True)}
        graph = {'15': {'class_type': 'LoadImage', 'inputs': {'image': ''}},
                 '43': {'class_type': 'BatchImagesNode', 'inputs': {'images.image0': ['15', 0]}},
                 '44': {'class_type': 'PreviewImage', 'inputs': {'images': ['43', 0]}},
                 '45': {'class_type': 'PreviewImage', 'inputs': {}}}
        self.assertIsNone(mod.missing_image(graph, ['45'], registry))
        self.assertIsNone(mod.missing_image({'15': graph['15']}, None, registry))
        for value in (None, '  ', '.', ' [input]'):
            graph['15']['inputs']['image'] = value
            self.assertEqual(mod.missing_image(graph, ['44'], registry), '15')
        for value in (['9', 0], 'photo.png'):
            graph['15']['inputs']['image'] = value
            self.assertIsNone(mod.missing_image(graph, None, registry))
        graph['15']['inputs']['image'] = ''

        @web.middleware
        async def identity(request, handler):
            request['user_id'] = 'demo'
            return await handler(request)

        async def queue(request):
            self.fail('empty image reached queue')

        app = web.Application(middlewares=[identity, mod.inline_video_guard(None, None)])
        for route in ('/prompt', '/api/prompt'):
            app.router.add_post(route, queue)
        with patch.dict('sys.modules', nodes=SimpleNamespace(NODE_CLASS_MAPPINGS=registry)):
            async with TestClient(TestServer(app)) as client:
                for route in ('/prompt', '/api/prompt'):
                    response = await client.post(route, json={'prompt': graph})
                    self.assertEqual(response.status, 400)
                    result = await response.json()
                    self.assertIn('15', result['node_errors'])
                    self.assertIn('15 号节点「加载图像」尚未选择图片', result['error']['message'])
                    self.assertFalse(result['error']['extra_info']['queued'])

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
