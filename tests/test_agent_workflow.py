"""Run with the ComfyUI Python environment; all generation is simulated locally."""

import asyncio
import contextvars
import copy
import importlib
import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from comfy.cli_args import args
args.cpu = True

import execution
import nodes as core_nodes
import torch
from PIL import Image
from comfy_execution.graph_utils import ExecutionBlocker


def package(name, path):
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module


package('workflow_am_tests', Path(__file__).resolve().parents[1] / 'utils')
package('workflow_llm_tests', ROOT / 'custom_nodes' / 'ComfyUI-LLM')
checkpoint_api = importlib.import_module('workflow_am_tests.checkpoint')
importlib.import_module('workflow_am_tests.executor_compat').install()
Store = importlib.import_module('workflow_am_tests.agent_tasks').AgentTaskStore
Scheduler = importlib.import_module('workflow_am_tests.scheduler_store').SchedulerStore
Routes = importlib.import_module('workflow_am_tests.agent_task_routes').AgentTaskRoutes
Workflow = importlib.import_module('workflow_am_tests.agent_workflow').AgentWorkflow
Dispatcher = importlib.import_module('workflow_am_tests.wan_workflow').WorkflowDispatcher
Checkpoint = importlib.import_module('workflow_am_tests.workflow_checkpoint').WorkflowCheckpoint
Storage = importlib.import_module('workflow_am_tests.checkpoint_storage').CheckpointStorage
History = importlib.import_module('workflow_am_tests.history_store').HistoryStore
llm = importlib.import_module('workflow_llm_tests.nodes')


class Source:
    RETURN_TYPES = ('IMAGE',)
    FUNCTION = 'run'
    calls = 0

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {}}

    def run(self):
        type(self).calls += 1
        return (torch.ones((1, 6, 8, 3)),)


class Sink:
    RETURN_TYPES = ()
    FUNCTION = 'run'
    OUTPUT_NODE = True
    values = []

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {'image': ('IMAGE',), 'text': ('STRING',), 'video': ('VIDEO',)}}

    def run(self, image, text, video):
        type(self).values.append((tuple(image.shape), text, video.get_stream_source()))
        return {'ui': {'text': [text]}, 'result': ()}


class Server:
    def __init__(self):
        self.client_id = 'test'
        self.last_node_id = None
        self.events = []

    def send_sync(self, event, data, sid=None):
        self.events.append((event, data))


class SideEffect:
    RETURN_TYPES = ()
    FUNCTION = 'run'
    OUTPUT_NODE = True
    calls = 0

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {'image': ('IMAGE',)}}

    def run(self, image):
        type(self).calls += 1
        return {'ui': {'text': ['saved once']}, 'result': ()}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.scheduler = Scheduler(str(self.root / 'scheduler.db'), max_concurrent_jobs_per_user=1)
        self.store = Store(self.root / 'agents.db')
        sessions = types.SimpleNamespace(
            _local_owner=lambda prompt_id: 'alice',
            users_db=types.SimpleNamespace(get_user=lambda **kw: ('alice', {'username': 'alice'})),
        )
        self.server = Server()
        self.routes = Routes(self.store, sessions, None, self.scheduler, self.server)
        self.workflow = Workflow(self.routes, self.root / 'checkpoints')
        # Production resumes through the dispatcher, which asks every provider.
        self.coordinator = Dispatcher([self.workflow], resume_interval=0)
        self.addCleanup(patch.stopall)
        patch.object(checkpoint_api, '_factory', self.workflow.checkpoint).start()
        patch.object(llm, '_agent_workflow', return_value=self.workflow).start()
        patch.object(llm, '_send_agent_progress').start()
        patch.object(llm, 'load_config', return_value={'allowed_output_roots': [str(self.root)]}).start()
        patch.object(llm, 'resolve_runtime_config', return_value={'timeout': 10}).start()
        self.worker = patch.object(llm, 'AgentWorkerClient').start()
        patch.dict(core_nodes.NODE_CLASS_MAPPINGS, {
            'WorkflowTestSource': Source, 'WorkflowTestSink': Sink,
            'WorkflowTestSideEffect': SideEffect,
            'ComfyUI-LLM Agent SDK': llm.AgentSDKNode,
        }).start()
        Source.calls = 0
        SideEffect.calls = 0
        Sink.values = []
        self.prompt = {
            'source': {'class_type': 'WorkflowTestSource', 'inputs': {}},
            'agent': {'class_type': 'ComfyUI-LLM Agent SDK', 'inputs': {
                'prompt': 'test', 'agent_model': 'gpt-6-astra', 'skill_override': 'auto',
                'image_model': 'gpt-image-2', 'thinking_level': 'high', 'output_dir': str(self.root),
                'max_agent_turns': 12, 'publish_to_oss': False, 'images': ['source', 0],
            }},
            'sink': {'class_type': 'WorkflowTestSink', 'inputs': {
                'image': ['agent', 0], 'text': ['agent', 1], 'video': ['agent', 2],
            }},
        }

    def enqueue(self, prompt_id='parent'):
        outputs = ['agent', 'sink'] + (['side'] if 'side' in self.prompt else [])
        self.scheduler.enqueue((0, prompt_id, self.prompt, {'client_id': 'test'}, outputs, {}),
                               'alice', 8180)

    def execute(self, port=8180, cache_type=execution.CacheType.CLASSIC, executor=None):
        item = self.scheduler.claim(port, port)
        self.assertIsNotNone(item)
        if executor is None:
            executor = execution.PromptExecutor(self.server, cache_type=cache_type,
                                                 cache_args={'ram': 0, 'ram_inactive': 0})
        self.last_executor = executor
        return executor.execute(copy.deepcopy(item[2]), item[1], item[3], item[4])

    def complete_agent(self):
        task = self.store.claim()
        self.assertIsNotNone(task)
        image = self.root / 'result.png'
        Image.new('RGB', (8, 6), 'red').save(image)
        video = self.root / 'result.mp4'
        video.write_bytes(b'fixture: no decoder is called')
        result = {'text': 'done', 'cost': '$0', 'artifacts': [
            {'path': str(image), 'content_type': 'image/png'},
            {'path': str(video), 'content_type': 'video/mp4'},
        ]}
        self.store.update(task['id'], task['lease'], state='completed', result=result)
        self.workflow.last_reconcile = 0
        self.coordinator.reconcile()
        return task

    def test_single_worker_releases_capacity_and_resumes_on_another_worker(self):
        self.enqueue()
        first = self.execute()
        self.assertTrue(first.success, first.status_messages)
        self.assertEqual(Source.calls, 1)
        self.assertEqual(Sink.values, [])
        self.assertIsNone(self.store.claim(), 'staged tasks must not run before suspension')
        self.assertTrue(self.workflow.suspend('parent', 8180))
        self.assertEqual(self.scheduler.get_job('parent')['status'], 'waiting')
        self.assertEqual(self.scheduler.idle_worker_ports('default'), [8180])
        self.assertEqual(self.scheduler.running_jobs('alice'), [])
        self.scheduler.enqueue((1, 'video', {}, {}, [], {}), 'alice', 8180)
        self.assertEqual(self.scheduler.claim(8180, 8180)[1], 'video')
        self.scheduler.complete('video', 8180, succeeded=True)
        task = self.complete_agent()
        second = self.execute(port=8181)
        self.assertTrue(second.success, second.status_messages)
        self.assertEqual(Source.calls, 1, 'completed upstream nodes must not repeat on another worker')
        self.assertEqual(Sink.values, [((1, 6, 8, 3), 'done', str(self.root / 'result.mp4'))])
        self.assertEqual(len(self.store.workflow_tasks('parent')), 1)
        self.assertEqual(self.store.workflow_tasks('parent')[0]['id'], task['id'])
        self.worker.assert_not_called()
        self.assertIsNone(checkpoint_api.current_checkpoint())
        self.assertIn('execution_waiting', [event for event, _ in self.server.events])

    def test_qwen_agent_pauses_and_restores_without_duplicate_submission(self):
        with patch.dict(core_nodes.NODE_CLASS_MAPPINGS, {'ComfyUI-LLM Qwen Agent': llm.QwenAgentNode}), \
                patch.object(llm, 'resolve_bailian_config', return_value={'timeout': 10}):
            self.prompt['agent']['class_type'] = 'ComfyUI-LLM Qwen Agent'
            self.prompt['agent']['inputs'].update(agent_model='qwen4-max', video_fps=0)
            self.enqueue()
            first = self.execute()
            self.assertTrue(first.success, first.status_messages)
            self.assertTrue(self.workflow.suspend('parent', 8180))
            task = self.complete_agent()
            self.assertEqual(task['job']['agent_provider'], 'bailian')
            second = self.execute(port=8181)
            self.assertTrue(second.success, second.status_messages)
            self.assertEqual(Source.calls, 1)
            self.assertEqual(len(Sink.values), 1)
            self.assertEqual(len(self.store.workflow_tasks('parent')), 1)
            self.worker.assert_not_called()

    def test_gemini_agent_pauses_and_restores_without_duplicate_submission(self):
        name = 'ComfyUI-LLM Gemini 4 Agent'
        registry = importlib.import_module('workflow_am_tests.checkpoint_registry').CheckpointRegistry
        self.workflow.registry = registry(self.scheduler.database)
        with patch.dict(core_nodes.NODE_CLASS_MAPPINGS, {name: llm.Gemini4AgentNode}):
            self.prompt['agent']['class_type'] = name
            self.prompt['agent']['inputs'].update(agent_model='gemini-4-argon', max_agent_turns=100)
            self.enqueue()
            first = self.execute()
            self.assertTrue(first.success, first.status_messages)
            self.assertTrue(self.workflow.suspend('parent', 8180))
            task = self.complete_agent()
            self.assertEqual(task['job']['agent_provider'], 'gemini')
            self.assertEqual(task['job']['max_agent_turns'], 100)
            second = self.execute(port=8181)
            self.assertTrue(second.success, second.status_messages)
            self.assertEqual(Source.calls, 1)
            self.assertEqual(len(Sink.values), 1)
            self.assertEqual(len(self.store.workflow_tasks('parent')), 1)
            self.assertEqual(self.workflow.registry.get('parent')['run_round'], 2)
            self.worker.assert_not_called()

    def test_resume_works_with_node_cache_disabled(self):
        self.enqueue()
        first = self.execute(cache_type=execution.CacheType.NONE)
        self.assertTrue(first.success, first.status_messages)
        self.workflow.suspend('parent', 8180)
        self.complete_agent()
        second = self.execute(cache_type=execution.CacheType.NONE)
        self.assertTrue(second.success, second.status_messages)
        self.assertEqual(Source.calls, 1)
        self.assertEqual(len(Sink.values), 1)

    def test_ram_pressure_cache_and_reused_executor_do_not_reuse_blockers(self):
        self.enqueue()
        first = self.execute(cache_type=execution.CacheType.RAM_PRESSURE)
        self.assertTrue(first.success, first.status_messages)
        self.workflow.suspend('parent', 8180)
        self.complete_agent()
        first.success = False  # An intervening workflow may have failed on this executor.
        second = self.execute(executor=self.last_executor)
        self.assertTrue(second.success, second.status_messages)
        self.assertEqual(Source.calls, 1)
        self.assertEqual(len(Sink.values), 1)

    def test_sequential_agents_resume_twice_without_repeating_first_agent(self):
        self.prompt['second'] = copy.deepcopy(self.prompt['agent'])
        self.prompt['second']['inputs']['images'] = ['agent', 0]
        for name, slot in [('image', 0), ('text', 1), ('video', 2)]:
            self.prompt['sink']['inputs'][name] = ['second', slot]
        self.enqueue()
        self.assertTrue(self.execute().success)
        self.workflow.suspend('parent', 8180)
        first_task = self.complete_agent()
        self.assertTrue(self.execute(port=8181).success)
        self.assertEqual(len(self.store.workflow_tasks('parent')), 2)
        self.assertEqual(Sink.values, [])
        self.workflow.suspend('parent', 8181)
        second_task = self.complete_agent()
        self.assertNotEqual(first_task['id'], second_task['id'])
        final = self.execute(port=8180)
        self.assertTrue(final.success, final.status_messages)
        self.assertEqual(Source.calls, 1)
        self.assertEqual(len(Sink.values), 1)
        self.assertEqual(len(self.store.workflow_tasks('parent')), 2)

    def queue_fixture(self):
        access_module = importlib.import_module('workflow_am_tests.access_control')
        access = access_module.AccessControl.__new__(access_module.AccessControl)
        access._current_user = contextvars.ContextVar("test_user", default=None)
        access.set_current_user_id("alice", True)
        access._claim_blocked = False
        access._claims = {}
        access._active_claim = None
        access._finishing = set()
        access._AccessControl__history_store = History(self.root / "result.db")
        access.agent_workflow = self.coordinator
        access.instance_port = 8180
        access.scheduler = self.scheduler
        access.cloud_archive = None
        access.server = self.server
        self.server.queue_updated = Mock()
        queue = types.SimpleNamespace(mutex=threading.RLock(), currently_running={}, history={})
        access._AccessControl__prompt_queue = queue
        access._persist_history_assets = Mock()
        access._index_history_assets = Mock()
        return access, queue

    def test_idle_worker_polls_again_without_a_local_submission(self):
        access, queue = self.queue_fixture()
        access._claim_queue_item = Mock(return_value=None)

        async def poll():
            wake = asyncio.Event()
            queue.on_change = wake.set
            self.assertIsNone(access.user_queue_get(timeout=0))
            await asyncio.wait_for(wake.wait(), timeout=2)
            access._claim_queue_item.assert_called_once_with(0)

        asyncio.run(poll())

    def test_checkpoint_init_failure_does_not_poison_next_prompt(self):
        for cache_type in (execution.CacheType.CLASSIC, execution.CacheType.RAM_PRESSURE):
            engine = execution.PromptExecutor(self.server, cache_type=cache_type,
                                              cache_args={'ram': 0, 'ram_inactive': 0})
            cache = engine.caches.outputs
            prompt = {'source': self.prompt['source'],
                      'side': {'class_type': 'WorkflowTestSideEffect', 'inputs': {'image': ['source', 0]}}}
            with patch.object(checkpoint_api, '_factory', side_effect=OSError('checkpoint unavailable')):
                failed = engine.execute(prompt, 'failed', {'client_id': 'test'}, ['side'])
            self.assertFalse(failed.success)
            self.assertEqual(failed.history_result, {'outputs': {}, 'meta': {}})
            errors = [data for event, data in failed.status_messages if event == 'execution_error']
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0]['exception_message'], 'checkpoint unavailable')
            self.assertIs(engine.caches.outputs, cache)
            self.assertIsNone(checkpoint_api.current_checkpoint())
            with patch.object(checkpoint_api, '_factory', None):
                result = engine.execute(prompt, 'next', {'client_id': 'test'}, ['side'])
            self.assertTrue(result.success, result.status_messages)
            self.assertEqual(result.history_result['outputs']['side']['text'], ['saved once'])

    def test_queue_completion_suspends_without_publishing_false_success_history(self):
        access_module = importlib.import_module('workflow_am_tests.access_control')
        access, queue = self.queue_fixture()
        self.enqueue()
        first = self.execute()
        wrapped = (0, 'parent', self.prompt, {}, ['agent', 'sink'], {}, 'alice')
        queue.currently_running[0] = wrapped
        status = execution.PromptQueue.ExecutionStatus('success', True, first.status_messages)
        with patch.object(access_module, 'INSTANCE_LOG_FILE', ''):
            access.user_queue_task_done(0, first.history_result, status)
        self.assertEqual(queue.history, {})
        self.assertEqual(queue.currently_running, {})
        self.assertEqual(self.scheduler.get_job('parent')['status'], 'waiting')
        self.assertIsNotNone(self.store.claim())

    def test_lost_parent_does_not_activate_and_next_job_completes(self):
        access, queue = self.queue_fixture()
        self.enqueue()
        first = self.execute()
        queue.currently_running[0] = (0, 'parent', self.prompt, {}, [], {}, 'alice')
        with patch('time.time', return_value=10**10):
            self.assertEqual(self.scheduler.heartbeat(8181, 101, 60), ['parent'])
        status = execution.PromptQueue.ExecutionStatus('success', True, first.status_messages)
        access.user_queue_task_done(0, first.history_result, status)
        self.assertFalse(access._claim_blocked)
        self.assertIsNone(access.get_current_user_id())
        self.assertEqual(queue.currently_running, {})
        self.assertEqual(queue.history, {})
        self.assertFalse(access._AccessControl__history_store.load(10))
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.scheduler.get_job('parent')['status'], 'worker_lost')
        self.enqueue('probe')
        self.assertEqual(self.scheduler.claim(8180, 8180)[1], 'probe')
        self.scheduler.complete('probe', 8180, True)
        self.assertEqual(self.scheduler.get_job('probe')['status'], 'completed')

    def test_execution_interrupted_preserves_cancellation_without_delivery_retry(self):
        access, queue = self.queue_fixture()
        access.cloud_archive = Mock()
        access.delivery_retry = Mock()
        self.enqueue()
        wrapped, claim = self.scheduler.claim(8180, 100, with_claim=True)
        queue.currently_running[1] = wrapped
        access._claims[1] = claim
        status = execution.PromptQueue.ExecutionStatus('error', False, [('execution_interrupted', {'node_id':'57'})])
        access.user_queue_task_done(1, {}, status)
        self.assertEqual('cancelled', self.scheduler.get_job('parent')['status'])
        self.assertFalse(access._claim_blocked)
        self.assertEqual('cancelled', access.cloud_archive.enqueue_completion.call_args.kwargs['generation_status'])
        access.delivery_retry.record_failure.assert_not_called()
        self.assertEqual('execution_interrupted', queue.history['parent']['status']['messages'][0][0])

    def test_late_completion_is_private_and_does_not_publish(self):
        access, queue = self.queue_fixture()
        access.cloud_archive = Mock()
        access.delivery_retry = Mock()
        self.enqueue()
        wrapped, claim = self.scheduler.claim(8180, 100, with_claim=True)
        queue.currently_running[1] = wrapped
        access._claims[1] = claim
        with patch("time.time", return_value=10**10):
            self.scheduler.heartbeat(8181, 101, 60)
        with self.assertLogs("ComfyUI-Account-Manager", "WARNING"):
            access.user_queue_task_done(1, {}, execution.PromptQueue.ExecutionStatus("success", True, []))
        access.user_queue_task_done(1, {}, None)
        self.assertFalse(queue.history)
        self.assertFalse(access._AccessControl__history_store.load(10))
        access._persist_history_assets.assert_not_called()
        access.delivery_retry.record_success.assert_not_called()
        access.cloud_archive.enqueue_completion.assert_not_called()
        self.assertFalse(access._claim_blocked)
        self.assertEqual(self.scheduler.get_job("parent")["status"], "worker_lost")

    def test_failed_history_staging_blocks_success_and_releases_mutex(self):
        access, queue = self.queue_fixture()
        self.enqueue()
        wrapped, claim = self.scheduler.claim(8180, 100, with_claim=True)
        queue.currently_running[1] = wrapped
        access._claims[1] = claim
        def fail(*args):
            self.assertFalse(queue.mutex._is_owned())
            raise OSError("disk full")
        with patch.object(access._AccessControl__history_store, "stage", side_effect=fail) as stage:
            with self.assertLogs("ComfyUI-Account-Manager", "ERROR"):
                access.user_queue_task_done(1, {}, None)
        stage.assert_called_once()
        self.assertTrue(access._claim_blocked)
        self.assertEqual(self.scheduler.get_job("parent")["status"], "running")
        self.assertFalse(queue.history)
        self.assertFalse(queue.currently_running)

    def test_unknown_wait_blocks_claims_without_false_success(self):
        for result in (None, False, ValueError('unexpected'), OSError('storage')):
            provider = None if result is None else Mock()
            if isinstance(result, Exception):
                provider.suspend.side_effect = result
            elif provider is not None:
                provider.suspend.return_value = result
            access, queue = self.queue_fixture()
            access.agent_workflow = provider
            queue.currently_running[0] = (0, 'parent', self.prompt, {}, [], {}, 'alice')
            status = execution.PromptQueue.ExecutionStatus('success', True, [('execution_waiting', {})])
            with self.assertLogs('ComfyUI-Account-Manager', 'ERROR'):
                access.user_queue_task_done(0, {}, status)
            self.assertTrue(access._claim_blocked)
            self.assertIsNone(access.get_current_user_id())
            self.assertEqual(queue.currently_running, {})
            self.assertEqual(queue.history, {})
            with patch.object(self.scheduler, 'claim') as claim:
                self.assertIsNone(access.user_queue_get(timeout=0))
                claim.assert_not_called()

    def test_completed_workflow_leaves_cleanup_to_reference_checked_collector(self):
        self.enqueue()
        self.execute()
        self.workflow.suspend('parent', 8180)
        self.complete_agent()
        second = self.execute()
        self.assertTrue(second.success)
        self.scheduler.complete('parent', 8180, succeeded=True)
        self.workflow.last_reconcile = 0
        self.coordinator.reconcile()
        self.assertEqual(self.store.workflow_tasks(), [])
        self.assertTrue(list((self.root / 'checkpoints').iterdir()))
        self.assertTrue((self.root / 'result.png').exists())
        self.assertTrue((self.root / 'result.mp4').exists())

    def test_budgeted_checkpoint_resumes_then_collects_after_delivery_history(self):
        history = History(self.root / 'history.sqlite3')
        storage = Storage(self.scheduler, self.root / 'checkpoints', self.store.path, history.database, self.root)
        self.scheduler.disk_budget = storage
        self.enqueue()
        self.execute()
        self.workflow.suspend('parent', 8180)
        self.assertEqual(storage.collect_one('parent')['reason'], 'job_waiting')
        self.complete_agent()
        resumed = self.execute(port=8181)
        self.assertTrue(resumed.success)
        self.assertEqual(Source.calls, 1)
        self.scheduler.complete('parent', 8181, succeeded=True)
        self.assertEqual(storage.collect_one('parent')['reason'], 'history_missing')
        history.save('parent', dict(resumed.history_result, status={'status_str': 'success'}), 100)
        self.assertGreater(storage.collect_one('parent')['reclaimed'], 0)
        self.assertEqual(list(storage.root.iterdir()), [])
        self.assertTrue((self.root / 'result.mp4').is_file())

    def test_lost_checkpoint_fails_without_repeating_source_or_agent(self):
        self.enqueue()
        self.execute()
        self.workflow.suspend('parent', 8180)
        self.complete_agent()
        checkpoint = Checkpoint(self.root / 'checkpoints', 'parent')
        checkpoint.path('source').unlink()
        second = self.execute()
        self.assertFalse(second.success)
        self.assertEqual(Source.calls, 1)
        self.assertEqual(Sink.values, [])
        self.worker.assert_not_called()

    def test_cancel_waiting_workflow_prevents_agent_claim_and_resume(self):
        self.enqueue()
        self.execute()
        self.workflow.suspend('parent', 8180)
        self.assertFalse(self.scheduler.cancel('parent', owner_id='bob'))
        self.assertTrue(self.scheduler.cancel('parent', owner_id='alice'))
        self.coordinator.reconcile()
        self.assertIsNone(self.store.claim())
        self.assertFalse(self.scheduler.resume('parent'))
        self.assertEqual(self.store.workflow_tasks('parent')[0]['state'], 'cancelled')

    def test_cancel_during_preparation_does_not_mark_blocked_workflow_successful(self):
        self.enqueue()
        self.execute()
        task = self.store.workflow_tasks('parent')[0]
        self.store.cancel(task['id'], 'alice')
        self.assertTrue(self.workflow.suspend('parent', 8180))
        self.coordinator.reconcile()
        with self.assertLogs(level='ERROR'):
            second = self.execute()
        self.assertFalse(second.success)
        self.assertEqual(Sink.values, [])
        self.assertIsNone(self.store.claim())

    def test_failed_agent_returns_error_without_resubmitting(self):
        self.enqueue()
        self.execute()
        self.workflow.suspend('parent', 8180)
        task = self.store.claim()
        self.store.update(task['id'], task['lease'], state='failed', error='provider failed')
        self.coordinator.reconcile()
        second = self.execute()
        self.assertFalse(second.success)
        self.assertIn('provider failed', str(second.status_messages))
        self.assertEqual(len(self.store.workflow_tasks('parent')), 1)
        self.worker.assert_not_called()

    def test_completed_output_branch_is_not_repeated_and_keeps_its_ui(self):
        self.prompt['side'] = {'class_type': 'WorkflowTestSideEffect', 'inputs': {'image': ['source', 0]}}
        self.enqueue()
        self.execute()
        self.workflow.suspend('parent', 8180)
        self.assertEqual(SideEffect.calls, 1)
        self.complete_agent()
        second = self.execute(port=8181)
        self.assertTrue(second.success, second.status_messages)
        self.assertEqual(SideEffect.calls, 1)
        self.assertEqual(second.history_result['outputs']['side']['text'], ['saved once'])

    def test_interrupted_agent_resumes_to_surface_failure_without_resubmitting(self):
        self.enqueue()
        self.execute()
        self.workflow.suspend('parent', 8180)
        task = self.store.claim()
        self.store.update(task['id'], task['lease'], state='recovery_required', error='service lost',
                          checkpoint={'text': 'saved delivery'})
        self.coordinator.reconcile()
        self.assertEqual(self.scheduler.get_job('parent')['status'], 'queued')
        second = self.execute()
        self.assertFalse(second.success)
        self.assertEqual(Source.calls, 1)
        self.assertEqual(len(self.store.workflow_tasks('parent')), 1)

    def test_stale_agent_activation_is_fenced_by_owner_and_claim(self):
        self.enqueue()
        _, claim = self.scheduler.claim(8180, 100, with_claim=True)
        for owner, token in (("alice", "old"), ("bob", claim), ("alice", claim)):
            self.store.create(owner, token, {"workflow_prompt_id": "parent", "workflow_claim_id": token},
                              staged=True)
        activate = lambda: self.store.activate_workflow("parent", self.scheduler.database)
        self.assertEqual(activate(), 0)
        self.scheduler.suspend("parent", 8180, claim_id=claim)
        self.assertEqual(activate(), 1)
        self.assertEqual(activate(), 0)
        task = self.store.claim()
        self.assertEqual(task["owner"], "alice")
        self.assertEqual(task["job"]["workflow_claim_id"], claim)

    def test_activation_recovers_after_exit_between_suspend_and_activate(self):
        self.enqueue()
        self.execute()
        self.scheduler.suspend('parent', 8180)
        self.assertIsNone(self.store.claim())
        self.coordinator.reconcile()
        self.assertIsNotNone(self.store.claim())

    def test_disk_checkpoint_preserves_video_trim_and_crop(self):
        checkpoint = Checkpoint(self.root / 'checkpoints', 'codec')
        video = self.root / 'video.mp4'
        video.write_bytes(b'fixture')
        view = llm.InputImpl.VideoFromFile(str(video), start_time=2, duration=3, crop=(1, 2, 3, 4))
        checkpoint.save('video', execution.CacheEntry(None, [[view]]))
        restored = checkpoint.load('video').outputs[0][0]
        options = importlib.import_module('workflow_am_tests.workflow_checkpoint').source_options(restored)
        self.assertEqual(options['start_time'], 2)
        self.assertEqual(options['duration'], 3)
        self.assertEqual(tuple(options['crop']), (1, 2, 3, 4))

    def test_blocked_results_are_not_written_to_checkpoint(self):
        checkpoint = Checkpoint(self.root / 'checkpoints', 'parent')
        checkpoint.save('blocked', execution.CacheEntry(None, [[ExecutionBlocker(None)]]))
        self.assertIsNone(checkpoint.load('blocked'))

    def test_enospc_preserves_previous_tensor_and_manifest(self):
        checkpoint = Checkpoint(self.root / 'checkpoints', 'atomic')
        checkpoint.save('source', execution.CacheEntry(None, [[torch.ones(2)]]))
        original_write = Path.write_text

        def write(path, *args, **kwargs):
            if path.name == 'manifest.tmp':
                raise OSError(28, 'No space left on device')
            return original_write(path, *args, **kwargs)

        with patch.object(Path, 'write_text', write):
            with self.assertRaises(OSError):
                checkpoint.save('source', execution.CacheEntry(None, [[torch.zeros(2)]]))
        restored = Checkpoint(self.root / 'checkpoints', 'atomic', resuming=True)
        self.assertTrue(torch.equal(restored.load('source').outputs[0][0], torch.ones(2)))
        self.assertEqual(len(list(checkpoint.directory.glob('*.pt'))), 1)


if __name__ == '__main__':
    unittest.main()
