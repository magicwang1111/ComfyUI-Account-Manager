"""Offline Kling handoff through the actual executor, scheduler and cloud poller."""
import copy
import importlib
import importlib.util
import sys
import time
import tempfile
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
import torch

am = types.ModuleType('kling_am')
am.__path__ = [str(ROOT / 'utils')]
sys.modules[am.__name__] = am
from kling_am import checkpoint, executor_compat
executor_compat.install()
from kling_am import async_video, cloud_poller, scheduler_store, wan_workflow, checkpoint_registry

PLUGIN = ROOT.parent / 'Comfyui-Kling-Wrapper' / 'py'
if PLUGIN.is_dir():
    spec = importlib.util.spec_from_file_location('kling_e2e', PLUGIN / '__init__.py',
                                                  submodule_search_locations=[str(PLUGIN)])
    plugin = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = plugin
    spec.loader.exec_module(plugin)
    kn = importlib.import_module('kling_e2e.nodes')


class Source:
    FUNCTION = 'run'
    RETURN_TYPES = ('IMAGE',)
    INPUT_TYPES = staticmethod(lambda: {'required': {}})
    calls = 0

    def run(self):
        Source.calls += 1
        return (torch.zeros((1, 64, 64, 3)),)


class Sink:
    FUNCTION = 'run'
    RETURN_TYPES = ()
    OUTPUT_NODE = True
    INPUT_TYPES = staticmethod(lambda: {'required': {'url': ('STRING',), 'vid': ('STRING',)}})
    result = None

    def run(self, url, vid):
        Sink.result = url, vid
        return ()


@unittest.skipUnless(PLUGIN.is_dir(), 'Kling checkout required')
class TestKling(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        db = str(root / 'scheduler.sqlite3')
        self.scheduler = scheduler_store.SchedulerStore(db, max_concurrent_jobs_per_user=4)
        routes = types.SimpleNamespace(scheduler=self.scheduler, sessions=types.SimpleNamespace(_local_owner=lambda p: 'u'))
        self.server = types.SimpleNamespace(client_id='test', last_node_id=None, send_sync=lambda *a, **k: None)
        def start(ledger, adapter, **kw):
            self.poller = cloud_poller.CloudPoller(ledger, adapter, providers=kw['providers'])
        self.ledger, _, _, kling = async_video.build_all({'kling_async_schedule': True}, 8180, db, routes,
            root/'checkpoints', checkpoint_registry.CheckpointRegistry(db), start_poller=start)
        self.dispatcher = wan_workflow.WorkflowDispatcher([kling], resume_interval=0)
        self.server.account_manager_kling_workflow = kling
        self.addCleanup(patch.stopall)
        patch.object(server.PromptServer, 'instance', self.server, create=True).start()
        patch.object(checkpoint, '_factory', self.dispatcher.checkpoint).start()
        patch.dict(nodes.NODE_CLASS_MAPPINGS, {**plugin.NODE_CLASS_MAPPINGS, 'Source': Source, 'Sink': Sink}).start()
        patch.object(kn, '_load_json_config', return_value={'api_key': 'test-only', 'provider_default': 'official'}).start()
        patch.object(kn, '_archive_reference').start()
        self.requests = patch.object(kn.Client, 'request').start()
        Source.calls = 0
        Sink.result = None
        self.prompt = {'1': {'class_type': 'Source', 'inputs': {}},
                       '36': {'class_type': 'Comfyui-Kling-Wrapper Image2Video', 'inputs': {
                           'model': 'kling-v3', 'image': ['1', 0], 'duration': '15', 'mode': 'pro', 'prompt': 'test'}},
                       '31': {'class_type': 'Sink', 'inputs': {'url': ['36', 0], 'vid': ['36', 1]}}}

    def execute(self, port):
        item = self.scheduler.claim(port, port)
        engine = execution.PromptExecutor(self.server, cache_type=execution.CacheType.CLASSIC,
                                           cache_args={'ram': 0, 'ram_inactive': 0})
        result_run = engine.execute(copy.deepcopy(item[2]), item[1], item[3], item[4])
        if any(key == 'execution_waiting' for key, _ in result_run.status_messages):
            self.assertTrue(self.dispatcher.suspend('p', port))
        else:
            self.scheduler.complete('p', port, result_run.success)
        return self.scheduler.get_job('p')['status']

    def enqueue(self):
        self.scheduler.enqueue((0, 'p', self.prompt, {'client_id': 'test'}, ['31'], {}), 'u', 8180)

    def test_resume(self):
        self.requests.side_effect = [{'data': {'task_id': 'abc'}}, {'data': {'task_status': 'processing'}},
            {'data': {'task_id': 'abc', 'task_status': 'succeed',
                      'task_result': {'videos': [{'url': 'https://example.com/test.mp4', 'id': 'v'}]}}}]
        self.enqueue()
        self.assertEqual(self.execute(8180), 'waiting')
        self.assertEqual(self.poller.run_once()['waiting'], 1)
        self.dispatcher.resume_ready()
        self.assertEqual(self.scheduler.get_job('p')['status'], 'waiting')
        with patch('time.time', return_value=time.time() + 10):
            self.assertEqual(self.poller.run_once()['finished'], 1)
        self.dispatcher.resume_ready()
        self.assertEqual(self.execute(8181), 'completed')
        self.assertEqual(Sink.result, ('https://example.com/test.mp4', 'v'))
        self.assertEqual(Source.calls, 1)
        self.assertEqual([c.args[0] for c in self.requests.call_args_list], ['POST', 'GET', 'GET'])
        self.assertNotIn('test-only', str(self.ledger.by_prompt('p')))

    def test_v45(self):
        self.prompt['36'] = {'class_type': 'Comfyui-Kling-Wrapper Kling 4.5 Text2Video',
                             'inputs': {'prompt': 'test'}}
        self.check_tasks_api()

    def test_v45_references(self):
        self.prompt['36'] = {'class_type': 'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video',
                             'inputs': {'prompt': '@image_1 and @image_2', 'image_1': ['1', 0],
                                        'image_2': ['1', 0], 'aspect_ratio': '9:16'}}
        with patch.object(Source, 'run', return_value=(torch.zeros((1, 300, 320, 3)),)):
            self.check_tasks_api()
        post = self.requests.call_args_list[0]
        self.assertEqual(post.args[1], '/image-to-video/kling-4.5-preview')
        self.assertEqual([item['type'] for item in post.kwargs['json']['contents']],
                         ['prompt', 'refer_image', 'refer_image'])

    def test_v4(self):
        self.prompt['36'] = {'class_type': 'Comfyui-Kling-Wrapper Kling 4.0 Text2Video',
                             'inputs': {'prompt': 'test'}}
        self.check_tasks_api()

    def test_turbo(self):
        self.prompt['36']['inputs'].update(model='kling-v3-turbo', duration='5')
        self.check_tasks_api()

    def check_tasks_api(self):
        self.requests.side_effect = [{'data': {'id': 'abc'}}, {'data': [{'id': 'abc', 'status': 'succeeded',
            'outputs': [{'type': 'video', 'url': 'https://example.com/video', 'id': 'v'}]}]}]
        self.enqueue()
        self.assertEqual(self.execute(8180), 'waiting')
        self.assertEqual(self.poller.run_once()['finished'], 1)
        self.dispatcher.resume_ready()
        self.assertEqual(self.execute(8181), 'completed')
        self.assertEqual(Sink.result, ('https://example.com/video', 'v'))
        self.assertEqual(self.requests.call_count, 2)

    def test_failed_provider_does_not_resubmit(self):
        self.requests.side_effect = [{'data': {'task_id': 'abc'}}, {'data': {'task_status': 'failed'}}]
        self.enqueue()
        self.assertEqual(self.execute(8180), 'waiting')
        self.assertEqual(self.poller.run_once()['finished'], 1)
        self.dispatcher.resume_ready()
        self.assertEqual(self.execute(8181), 'failed')
        self.assertEqual(self.requests.call_count, 2)

    def test_no_retry_on_unknown(self):
        self.requests.side_effect = TimeoutError('timeout')
        self.enqueue()
        self.assertEqual(self.execute(8180), 'failed')
        self.assertEqual(self.ledger.by_prompt('p')[0]['state'], 'submission_unknown')
        self.poller.run_once()
        self.requests.assert_called_once()


if __name__ == '__main__':
    unittest.main()
