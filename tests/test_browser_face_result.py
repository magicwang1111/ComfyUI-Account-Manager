"""Verify the execution adapter with the actual offline ComfyUI executor."""
import asyncio
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parents[1]))
from comfy.cli_args import args
args.cpu = True
import execution
import nodes
import server

package = types.ModuleType('face_result_am')
package.__path__ = [str(ROOT)]
sys.modules[package.__name__] = package
from face_result_am.nodes import NODE_CLASS_MAPPINGS


class Source:
    FUNCTION = 'run'
    RETURN_TYPES = ('VIDEO', 'VIDEO')
    INPUT_TYPES = staticmethod(lambda: {'required': {}})

    def run(self):
        return 'original', 'blurred'


class Sink:
    OUTPUT_NODE = True
    FUNCTION = 'run'
    RETURN_TYPES = ()
    INPUT_TYPES = staticmethod(lambda: {'required': {'video': ('VIDEO',), 'ok': ('BOOLEAN',),
                                                     'hint': ('STRING',), 'report': ('STRING',)}})
    result = None

    def run(self, **kwargs):
        Sink.result = kwargs
        return ()


class TestBrowserFaceResult(unittest.TestCase):
    def test_executor(self):
        prompt = {'1': {'class_type': 'Source', 'inputs': {}},
                  '2': {'class_type': 'AMBrowserFaceResult', 'inputs': {
                      'source': ['1', 0], 'masked': ['1', 1], 'frames': 48, 'faces': 2,
                      'cross_check': True, 'pad': .35, 'label': 'target', 'size_bytes': 420000}},
                  '3': {'class_type': 'Sink', 'inputs': {
                      'video': ['2', 0], 'ok': ['2', 1], 'hint': ['2', 2], 'report': ['2', 3]}}}
        instance = types.SimpleNamespace(client_id='test', last_node_id=None, send_sync=lambda *a, **k: None)
        with patch.dict(nodes.NODE_CLASS_MAPPINGS, {**NODE_CLASS_MAPPINGS, 'Source': Source, 'Sink': Sink}), \
                patch.object(server.PromptServer, 'instance', instance, create=True):
            valid = asyncio.run(execution.validate_prompt('offline', prompt, None))
            self.assertTrue(valid[0], valid[1:])
            engine = execution.PromptExecutor(instance, cache_type=execution.CacheType.CLASSIC,
                                               cache_args={'ram': 0, 'ram_inactive': 0})
            result_run = engine.execute(prompt, 'offline', {'client_id': 'test'}, ['3'])
            self.assertTrue(result_run.success, result_run.status_messages)
            self.assertEqual('blurred', Sink.result['video'])
            self.assertTrue(Sink.result['ok'])
            self.assertIn('target', Sink.result['hint'])
            self.assertEqual(96, json.loads(Sink.result['report'])['faces_total'])

    def test_no_passthrough_as_success(self):
        with self.assertRaises(ValueError):
            obj = object()
            NODE_CLASS_MAPPINGS['AMBrowserFaceResult']().result(obj, obj, '', 48, 1, .35, True, 10)
