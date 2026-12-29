"""End-to-end Wan delivery through the real executor, plugin and hook.

Run with the ComfyUI Python environment. Nothing is billed: the real Wan
plugin client talks to a local fake provider that also serves a real MP4.

The chain under test is the one the download-hook incident broke:

    real Wan generation node -> real Account Manager hook (WanWorkflow)
    -> real checkpoint and disk budget -> fake provider
    -> real Wan download node -> MP4 on disk -> history outputs

Agent tasks are completed through the task store, as in test_agent_workflow,
so mixed Agent + Wan prompts resume through the real coordinator.
"""

import copy
import contextvars
import threading
import importlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
AM_ROOT = TESTS.parent
COMFY_ROOT = AM_ROOT.parents[1]
WAN_DIR = Path(os.environ.get("ACCOUNT_MANAGER_WAN_PLUGIN_DIR") or AM_ROOT.parent / "ComfyUI-Wan3.0-API")
sys.path.insert(0, str(COMFY_ROOT))
sys.path.insert(0, str(TESTS))

from comfy.cli_args import args  # noqa: E402

args.cpu = True

import av  # noqa: E402
import execution  # noqa: E402
import folder_paths  # noqa: E402
import nodes as core_nodes  # noqa: E402
import numpy as np  # noqa: E402
import torch  # noqa: E402

from fault_provider import FakeProvider  # noqa: E402


def package(name, path):
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module


package("e2e_am", AM_ROOT / "utils")
from e2e_am import checkpoint as checkpoint_api, executor_compat
executor_compat.install()
package("e2e_llm", COMFY_ROOT / "custom_nodes" / "ComfyUI-LLM")
Scheduler = importlib.import_module("e2e_am.scheduler_store").SchedulerStore
AgentStore = importlib.import_module("e2e_am.agent_tasks").AgentTaskStore
AgentRoutes = importlib.import_module("e2e_am.agent_task_routes").AgentTaskRoutes
AgentWorkflow = importlib.import_module("e2e_am.agent_workflow").AgentWorkflow
wan_workflow = importlib.import_module("e2e_am.wan_workflow")
CloudCallStore = importlib.import_module("e2e_am.cloud_calls").CloudCallStore
WanAdapter = importlib.import_module("e2e_am.wan_adapter").WanAdapter
CloudPoller = importlib.import_module("e2e_am.cloud_poller").CloudPoller
Storage = importlib.import_module("e2e_am.checkpoint_storage").CheckpointStorage
Registry = importlib.import_module("e2e_am.checkpoint_registry").CheckpointRegistry
delivery = importlib.import_module("e2e_am.delivery_retry")
llm = importlib.import_module("e2e_llm.nodes")

spec = importlib.util.spec_from_file_location(
    "wan3_e2e", WAN_DIR / "__init__.py", submodule_search_locations=[str(WAN_DIR)]
)
wan_package = importlib.util.module_from_spec(spec)
sys.modules["wan3_e2e"] = wan_package
spec.loader.exec_module(wan_package)
wan_nodes = sys.modules["wan3_e2e.nodes"]

GIB = 1024 ** 3


def tiny_mp4():
    buffer = io.BytesIO()
    with av.open(buffer, mode="w", format="mp4") as container:
        stream = container.add_stream("libx264" if "libx264" in av.codecs_available else "mpeg4", rate=8)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        for index in range(8):
            frame = av.VideoFrame.from_ndarray(np.full((48, 64, 3), index * 30, dtype=np.uint8), format="rgb24")
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    return buffer.getvalue()


VIDEO = tiny_mp4()


class Source:
    RETURN_TYPES = ("IMAGE",)
    FUNCTION = "run"
    calls = 0

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {}}

    def run(self):
        type(self).calls += 1
        return (torch.ones((1, 256, 256, 3)),)


class TextSink:
    RETURN_TYPES = ()
    FUNCTION = "run"
    OUTPUT_NODE = True
    values = []

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("STRING",)}}

    def run(self, text):
        type(self).values.append(text)
        return {"ui": {"text": [text]}, "result": ()}


class Server:
    def __init__(self):
        self.client_id = "test"
        self.last_node_id = None
        self.events = []

    def send_sync(self, event, data, sid=None):
        self.events.append((event, data))


@unittest.skipUnless((WAN_DIR / "nodes.py").is_file(), "Wan plugin checkout not found")
class WanFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "output"
        self.output.mkdir()
        database = str(self.root / "scheduler.sqlite3")
        self.scheduler = Scheduler(database, max_concurrent_jobs_per_user=4)
        self.agents = AgentStore(self.root / "agents.sqlite3")
        sessions = types.SimpleNamespace(
            _local_owner=lambda prompt_id: "alice",
            users_db=types.SimpleNamespace(get_user=lambda **kw: ("alice", {"username": "alice"})),
        )
        self.server = Server()
        routes = AgentRoutes(self.agents, sessions, None, self.scheduler, self.server)
        checkpoints = self.root / "checkpoints"
        self.storage = Storage(self.scheduler, checkpoints, self.agents.path,
                               str(self.root / "history.sqlite3"), self.output)
        self.scheduler.disk_budget = self.storage
        registry = Registry(database)

        self.provider = FakeProvider().__enter__()
        self.addCleanup(self.provider.__exit__)
        self.provider.video = VIDEO
        self.ledger = CloudCallStore(database)
        self.adapter = WanAdapter(self.ledger, plugin_dir=str(WAN_DIR), lease_owner="e2e-poller")
        opc = self.adapter._package.module("opc")
        settings = self.adapter._package.config.OpcConfig(
            api_key="e2e", base_url=self.provider.base_url, poll_interval=1,
            request_timeout=10, max_wait_seconds=3600,
        )
        self.adapter.provider = lambda: "opc"
        self.adapter._client = lambda provider: (opc.OpcClient(settings), settings)
        self.adapter._account_ref = lambda provider: "e2e-account"
        self.adapter._next_poll = lambda call: 0
        self.poller = CloudPoller(self.ledger, self.adapter)

        self.agent_workflow = AgentWorkflow(routes, checkpoints)
        self.agent_workflow.registry = registry
        self.wan = wan_workflow.WanWorkflow(routes, checkpoints, ledger=self.ledger,
                                            adapter=self.adapter, registry=registry)
        self.dispatcher = wan_workflow.WorkflowDispatcher([self.agent_workflow, self.wan], resume_interval=0)

        self.addCleanup(patch.stopall)
        patch.object(checkpoint_api, "_factory", self.dispatcher.checkpoint).start()
        patch.object(wan_nodes, "_workflow_hook", return_value=self.wan).start()
        patch.object(wan_nodes, "load_json_config",
                     return_value={"provider": "opc", "opc_api_key": "e2e"}).start()
        patch.object(folder_paths, "get_output_directory", return_value=str(self.output)).start()
        patch.object(llm, "_agent_workflow", return_value=self.agent_workflow).start()
        patch.object(llm, "_send_agent_progress").start()
        patch.object(llm, "load_config", return_value={"allowed_output_roots": [str(self.root)]}).start()
        patch.object(llm, "resolve_runtime_config", return_value={"timeout": 10}).start()
        patch.object(llm, "AgentWorkerClient").start()
        patch.dict(core_nodes.NODE_CLASS_MAPPINGS, {
            **wan_nodes.NODE_CLASS_MAPPINGS,
            "E2ESource": Source, "E2ETextSink": TextSink,
            "ComfyUI-LLM Agent SDK": llm.AgentSDKNode,
        }).start()
        Source.calls = 0
        TextSink.values = []

        self.written = []
        original = self.storage.written
        patch.object(self.storage, "written",
                     side_effect=lambda prompt_id, size: (self.written.append((prompt_id, size)),
                                                          original(prompt_id, size))[1]).start()

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def wan_nodes_for(prompt_text):
        return {
            "wan": {"class_type": "Wan 3.0 API Text To Video", "inputs": {
                "model_version": "3.0", "prompt": prompt_text, "resolution": "480P",
                "aspect_ratio": "16:9", "duration": 5,
            }},
            "preview": {"class_type": "Wan 3.0 API Preview Video", "inputs": {"video_url": ["wan", 0]}},
        }

    def agent_node(self):
        return {"class_type": "ComfyUI-LLM Agent SDK", "inputs": {
            "prompt": "write a prompt", "agent_model": "gpt-6-astra", "skill_override": "auto",
            "image_model": "gpt-image-2", "thinking_level": "high", "output_dir": str(self.root),
            "max_agent_turns": 12, "publish_to_oss": False, "images": ["source", 0],
        }}

    def enqueue(self, prompt, outputs, prompt_id="parent"):
        self.prompt = prompt
        self.scheduler.enqueue((0, prompt_id, prompt, {"client_id": "test"}, outputs, {}), "alice", 8180)

    def run_round(self, port, prompt_id="parent"):
        """Claim, execute, then do what the queue does with the outcome."""
        item = self.scheduler.claim(port, port)
        self.assertIsNotNone(item, "nothing to claim")
        self.assertEqual(prompt_id, item[1])
        executor = execution.PromptExecutor(self.server, cache_type=execution.CacheType.CLASSIC,
                                            cache_args={"ram": 0, "ram_inactive": 0})
        result_run = executor.execute(copy.deepcopy(item[2]), item[1], item[3], item[4])
        waiting = any(event == "execution_waiting" for event, _ in result_run.status_messages)
        if result_run.success and waiting:
            self.assertTrue(self.dispatcher.suspend(prompt_id, port))
        else:
            self.scheduler.complete(prompt_id, port, result_run.success)
        return result_run, waiting

    def complete_agent(self, text="a cat on the moon"):
        task = self.agents.claim()
        self.assertIsNotNone(task)
        self.agents.update(task["id"], task["lease"], state="completed",
                           result={"text": text, "cost": "$0", "artifacts": []})
        self.agent_workflow.last_reconcile = 0
        self.agent_workflow.reconcile()

    def delivered_file(self, executor):
        images = executor.history_result["outputs"]["preview"]["images"]
        self.assertEqual(1, len(images))
        path = self.output / images[0]["subfolder"] / images[0]["filename"]
        self.assertTrue(path.is_file(), path)
        return path

    def assert_valid_video(self, path):
        self.assertEqual(VIDEO, path.read_bytes())
        with av.open(str(path)) as container:
            stream = container.streams.video[0]
            self.assertEqual((64, 48), (stream.width, stream.height))
            self.assertEqual(8, sum(1 for _ in container.decode(stream)))
        self.assertEqual([], list(path.parent.glob("*.part")))

    def assert_download_charged(self, prompt_id="parent"):
        self.assertIn((prompt_id, len(VIDEO)), self.written)
        with closing(self.ledger._connect()) as db:
            inflight = db.execute("SELECT inflight FROM scheduler_disk_reservations WHERE prompt_id=?",
                                  (prompt_id,)).fetchone()
        self.assertEqual(0, inflight[0])

    # -- scenarios ----------------------------------------------------------


class WanEndToEndTests(WanFixture):
    def test_late_suspension_then_local_probe(self):
        """Set AM_LOSS_ROUNDS=100 for the repeated T01 gate."""
        access_module = importlib.import_module("e2e_am.access_control")
        queue = types.SimpleNamespace(mutex=threading.RLock(), currently_running={}, history={}, task_counter=0)
        self.server.prompt_queue = queue
        self.server.queue_updated = lambda: None
        access = access_module.AccessControl.__new__(access_module.AccessControl)
        # This scheduler fixture uses synthetic nodes and an empty probe.
        # Admit only the exact graph and owner submitted by this fixture.
        def check_fixture(graph, owner):
            self.assertEqual(owner, 'alice')
            self.assertEqual(graph, self.prompt)

        access.check_workflow = check_fixture
        access._AccessControl__prompt_queue = queue
        access._current_user = contextvars.ContextVar("test_user", default=None)
        access._claim_blocked = False
        access.scheduler = self.scheduler
        access.worker_resource_class = "default"
        access.instance_port = 8180
        access.server = self.server
        access.agent_workflow = self.dispatcher
        access.cloud_archive = None
        access._claims = {}
        access._active_claim = None
        self.ledger.active_claim = access.active_claim
        self.agent_workflow.active_claim = access.active_claim
        access._finishing = set()
        access._AccessControl__history_store = importlib.import_module("e2e_am.history_store").HistoryStore(
            self.root / "result.db")
        access._persist_history_assets = lambda *args: None
        access._index_history_assets = lambda *args: None
        patch.object(access_module, "INSTANCE_LOG_FILE", "").start()
        rounds = int(os.environ.get("AM_LOSS_ROUNDS", "1"))
        self.assertGreater(rounds, 0)
        # Tiny fixtures retain reservations for lost jobs until collection.
        self.storage.job_bytes = self.storage.delivery_bytes = 1024 * 1024
        for kind in ("agent", "wan"):
            for index in range(rounds):
                key = f"{kind}-{index}"
                before = self.provider.posts
                if kind == "agent":
                    prompt = {"source": {"class_type": "E2ESource", "inputs": {}}, "agent": self.agent_node()}
                    prompt.update(self.wan_nodes_for(["agent", 1]))
                else:
                    prompt = self.wan_nodes_for("test")
                self.enqueue(prompt, ["preview"], key)
                item, token = access.user_queue_get(timeout=1)
                self.assertEqual(item[1], key)
                executor = execution.PromptExecutor(self.server, cache_type=execution.CacheType.CLASSIC,
                                                    cache_args={"ram": 0, "ram_inactive": 0})
                result_run = executor.execute(copy.deepcopy(item[2]), key, item[3], item[4])
                self.assertTrue(result_run.success)
                self.assertIn("execution_waiting", [event for event, _ in result_run.status_messages])
                self.assertEqual(self.provider.posts, before + int(kind == "wan"))
                with patch("time.time", return_value=10**10):
                    self.assertEqual(self.scheduler.heartbeat(8181, 101, 60), [key])
                status = execution.PromptQueue.ExecutionStatus("success", True, result_run.status_messages)
                with self.assertLogs("ComfyUI-Account-Manager", "WARNING"):
                    access.user_queue_task_done(token, result_run.history_result, status)
                self.assertNotIn(key, queue.history)
                self.assertFalse(queue.currently_running)
                self.assertEqual(self.scheduler.get_job(key)["status"], "worker_lost")
                self.assertIsNone(self.agents.claim())
                probe = "probe-" + key
                self.enqueue({}, [], probe)
                item, token = access.user_queue_get(timeout=1)
                self.assertEqual(item[1], probe)
                access.user_queue_task_done(token, {}, execution.PromptQueue.ExecutionStatus("success", True, []))
                self.assertEqual(self.scheduler.get_job(probe)["status"], "completed")
                self.assertEqual(self.provider.posts, before + int(kind == "wan"))

    def test_wan_video_is_submitted_once_waited_off_worker_and_delivered(self):
        self.enqueue(self.wan_nodes_for("a cat"), ["preview"])

        first, waiting = self.run_round(8180)
        self.assertTrue(first.success, first.status_messages)
        self.assertTrue(waiting, "the worker must be released while the provider works")
        self.assertEqual("waiting", self.scheduler.get_job("parent")["status"])
        self.assertEqual(1, self.provider.posts)

        self.provider.task_status = "RUNNING"
        self.poller.run_once()
        self.assertEqual(0, self.dispatcher.resume_ready(), "still generating")
        self.provider.task_status = "SUCCEEDED"
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())

        second, waiting = self.run_round(8181)
        self.assertTrue(second.success, second.status_messages)
        self.assertFalse(waiting)
        self.assertEqual(1, self.provider.posts, "resume and download must not pay again")
        self.assertEqual(1, self.provider.downloads)
        self.assert_valid_video(self.delivered_file(second))
        self.assert_download_charged()
        self.assertEqual("completed", self.scheduler.get_job("parent")["status"])

    def test_a_second_list_item_downloads_through_the_same_hook(self):
        # Non-zero list indexes are what the incident's wrong tuple index hit.
        prompt = self.wan_nodes_for("a cat")
        prompt["wan"]["inputs"]["prompt"] = ["texts", 0]
        prompt["texts"] = {"class_type": "E2EList", "inputs": {}}

        class TextList:
            RETURN_TYPES = ("STRING",)
            OUTPUT_IS_LIST = (True,)
            FUNCTION = "run"

            @classmethod
            def INPUT_TYPES(cls):
                return {"required": {}}

            def run(self):
                return (["first", "second"],)

        patch.dict(core_nodes.NODE_CLASS_MAPPINGS, {"E2EList": TextList}).start()
        self.enqueue(prompt, ["preview"])

        self.assertTrue(self.run_round(8180)[1])
        self.assertEqual(2, self.provider.posts)
        calls = self.ledger.by_prompt("parent")
        self.assertEqual([0, 1], [call["list_index"] for call in calls])
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())

        second, _ = self.run_round(8181)
        self.assertTrue(second.success, second.status_messages)
        self.assertEqual(2, self.provider.posts)
        images = second.history_result["outputs"]["preview"]["images"]
        self.assertEqual(2, len(images))
        for image in images:
            self.assert_valid_video(self.output / image["subfolder"] / image["filename"])

    def test_agent_then_wan_resumes_round_by_round_without_repeating_work(self):
        prompt = {"source": {"class_type": "E2ESource", "inputs": {}}, "agent": self.agent_node()}
        prompt.update(self.wan_nodes_for(["agent", 1]))
        self.enqueue(prompt, ["preview"])

        _, waiting = self.run_round(8180)
        self.assertTrue(waiting)
        self.assertEqual(0, self.provider.posts, "Wan depends on the Agent text")
        self.assertEqual(0, self.dispatcher.resume_ready(), "Agent still running")
        self.complete_agent("a cat on the moon")
        self.assertEqual(1, self.dispatcher.resume_ready())

        _, waiting = self.run_round(8181)
        self.assertTrue(waiting, "second round waits for Wan")
        self.assertEqual(1, self.provider.posts)
        self.assertIn("a cat on the moon", json.dumps(self.provider.payloads[0], ensure_ascii=False))
        self.assertEqual(2, self.scheduler.get_job("parent")["wait_round"])
        self.assertEqual(0, self.dispatcher.resume_ready(), "the Agent being done must not wake round 2")
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())

        final, waiting = self.run_round(8182)
        self.assertTrue(final.success, final.status_messages)
        self.assertFalse(waiting)
        self.assertEqual(1, Source.calls, "upstream ran once across three rounds")
        self.assertEqual(1, len(self.agents.workflow_tasks("parent")))
        self.assertEqual(1, self.provider.posts)
        self.assert_valid_video(self.delivered_file(final))

    def test_parallel_agent_and_wan_wait_for_each_other_in_one_round(self):
        prompt = {
            "source": {"class_type": "E2ESource", "inputs": {}},
            "agent": self.agent_node(),
            "sink": {"class_type": "E2ETextSink", "inputs": {"text": ["agent", 1]}},
        }
        prompt.update(self.wan_nodes_for("a dog"))
        self.enqueue(prompt, ["preview", "sink"])

        _, waiting = self.run_round(8180)
        self.assertTrue(waiting)
        self.assertEqual(1, self.provider.posts, "independent Wan branch submits in the same round")

        self.poller.run_once()
        self.assertEqual(0, self.dispatcher.resume_ready(), "Wan done, Agent still running")
        self.complete_agent("done")
        self.assertEqual(1, self.dispatcher.resume_ready())
        self.assertEqual(0, self.dispatcher.resume_ready(), "resumes once")

        final, waiting = self.run_round(8181)
        self.assertTrue(final.success, final.status_messages)
        self.assertFalse(waiting)
        self.assertEqual(["done"], TextSink.values)
        self.assertEqual(1, self.provider.posts)
        self.assert_valid_video(self.delivered_file(final))


class HappyWanEndToEndTests(WanFixture):
    def setUp(self):
        super().setUp()
        happy = importlib.import_module("wan3_e2e.happywan_nodes")
        patch.dict(core_nodes.NODE_CLASS_MAPPINGS, happy.NODE_CLASS_MAPPINGS).start()
        config = self.adapter._package.config
        settings = config.OpcConfig(api_key="local", base_url=self.provider.base_url + "/v1",
                                    poll_interval=1, request_timeout=10, max_wait_seconds=3600)
        patch.object(happy, "load_json_config", return_value={"provider": "bailian"}).start()
        patch.object(happy, "load_bailian_config", return_value=settings).start()
        patch.object(config, "load_json_config", return_value={"provider": "opc"}).start()
        patch.object(config, "load_bailian_config", return_value=settings).start()
        self.attach_worker("first")
        self.graph = {
            "wan": {"class_type": "HappyWan Preview Text To Video", "inputs": {
                "prompt": "a cat", "resolution": "720P", "ratio": "16:9", "duration": 5,
                "audio": True, "return_last_frame": True}},
            "preview": {"class_type": "Wan 3.0 API Preview Video", "inputs": {"video_url": ["wan", 0]}},
            "frame": {"class_type": "E2ETextSink", "inputs": {"text": ["wan", 2]}},
        }

    def attach_worker(self, owner):
        database = str(self.root / "scheduler.sqlite3")
        self.scheduler = Scheduler(database, max_concurrent_jobs_per_user=4)
        self.scheduler.disk_budget = Storage(self.scheduler, self.wan.root, self.agents.path,
                                             str(self.root / "history.sqlite3"), self.output)
        routes = AgentRoutes(self.agents, self.wan.sessions, None, self.scheduler, self.server)
        self.ledger = CloudCallStore(database)
        adapter = WanAdapter(self.ledger, plugin_dir=str(WAN_DIR), lease_owner=owner)
        adapter._next_poll = lambda call: 0
        self.wan = wan_workflow.WanWorkflow(routes, self.wan.root, ledger=self.ledger,
                                             adapter=adapter, registry=Registry(database))
        self.poller = CloudPoller(self.ledger, adapter, providers=self.wan.PROVIDERS)
        self.dispatcher = wan_workflow.WorkflowDispatcher([self.wan], resume_interval=0)
        patch.object(checkpoint_api, "_factory", self.dispatcher.checkpoint).start()
        patch.object(wan_nodes, "_workflow_hook", return_value=self.wan).start()

    def test_resume_on_another_worker(self):
        self.check_resume()

    def check_resume(self):
        self.enqueue(self.graph, ["preview", "frame"])
        first, waiting = self.run_round(8180)
        self.assertTrue(waiting, first.status_messages)
        self.assertEqual([], TextSink.values)
        self.assertEqual("happywan", self.ledger.by_prompt("parent")[0]["provider"])
        self.assertEqual(self.graph["wan"]["inputs"].get("model", "happywan"), self.provider.payloads[0]["model"])
        happy = importlib.import_module("wan3_e2e.happywan_nodes")
        patch.object(happy, "load_json_config", return_value={"provider": "opc"}).start()
        self.attach_worker("second")
        self.provider.task_status = "RUNNING"
        self.assertEqual(1, self.poller.run_once()["waiting"])
        self.assertEqual(0, self.dispatcher.resume_ready())
        self.provider.task_status = "SUCCEEDED"
        self.assertEqual(1, self.poller.run_once()["finished"])
        self.assertEqual(1, self.dispatcher.resume_ready())
        second, waiting = self.run_round(8181)
        self.assertTrue(second.success, second.status_messages)
        self.assertFalse(waiting)
        self.assert_valid_video(self.delivered_file(second))
        self.assertEqual([self.provider.base_url + "/last.jpg"], TextSink.values)
        refs = json.loads(self.ledger.by_prompt("parent")[0]["result_refs"])
        self.assertEqual("req-task-1", refs["request_id"])
        self.assertEqual(1, self.provider.posts)

    def test_prime_resume_on_another_worker(self):
        self.graph["wan"]["inputs"]["model"] = "happywan-prime"
        self.check_resume()

    def check_media(self, kind, inputs):
        happy = importlib.import_module("wan3_e2e.happywan_nodes")
        package = self.wan.adapter._package
        oss = types.SimpleNamespace(prefix="local", signed_url_expires=7200)
        patch.object(happy, "load_oss_config", return_value=oss).start()
        patch.object(package.config, "load_oss_config", return_value=oss).start()
        client = patch.object(package.module("oss_client"), "OssClient").start().return_value.__enter__.return_value
        client.upload.return_value = types.SimpleNamespace(object_key="key", url=self.provider.base_url + "/input.jpg")
        self.graph["source"] = {"class_type": "E2ESource", "inputs": {}}
        self.graph["wan"]["class_type"] = f"HappyWan Preview {kind} To Video"
        self.graph["wan"]["inputs"].update(inputs)
        self.check_resume()
        client.upload.assert_called_once()
        client.delete.assert_called_once_with("key")

    def test_first_frame(self):
        self.check_media("Frame", {"first_frame": ["source", 0]})

    def test_reference(self):
        self.check_media("Reference", {"image_01": ["source", 0], "reference_task_type": "reference"})

    def test_lost_submission_response_never_resends(self):
        self.enqueue(self.graph, ["preview", "frame"])
        self.provider.mode = "drop"
        first, waiting = self.run_round(8180)
        self.assertFalse(first.success)
        self.assertFalse(waiting)
        self.attach_worker("second")
        self.assertEqual(0, self.poller.run_once()["due"])
        self.assertEqual("submission_unknown", self.ledger.by_prompt("parent")[0]["state"])
        context = ("parent", "wan", 0, types.SimpleNamespace())
        with patch.object(self.wan, "_context", return_value=context):
            with self.assertRaisesRegex(ValueError, "停止自动重试"):
                self.wan.replay()
        self.assertEqual(1, self.provider.posts)


class DeliveryRetryEndToEndTests(WanFixture):
    def test_transient_download_wait_resumes_downstream_on_another_worker(self):
        graph = self.wan_nodes_for("a cat")
        graph["sink"] = {"class_type": "E2ETextSink", "inputs": {"text": ["preview", 0]}}
        self.enqueue(graph, ["preview", "sink"])
        self.assertTrue(self.run_round(8180)[1])
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())
        self.provider.video_failures = 4
        with patch.object(wan_nodes, "DOWNLOAD_DELAYS", (0, 0, 0)):
            paused, waiting = self.run_round(8181)
        self.assertTrue(waiting, paused.status_messages)
        self.assertFalse(TextSink.values)
        self.assertEqual(0, self.dispatcher.resume_ready())
        row, = self.ledger.by_prompt("parent")
        self.assertEqual("succeeded", row["state"])
        self.assertTrue(self.ledger.update_video_delivery(row, download_retry_at=1))
        self.assertEqual(1, self.dispatcher.resume_ready())
        done, waiting = self.run_round(8182)
        self.assertTrue(done.success, done.status_messages)
        self.assertFalse(waiting)
        self.assertEqual(1, self.provider.posts)
        self.assertEqual(5, self.provider.downloads)
        path = self.delivered_file(done)
        self.assert_valid_video(path)
        self.assertEqual([str(path)], TextSink.values)

    def test_a_failed_download_is_retried_without_paying_again(self):
        retry = delivery.DeliveryRetry(self.scheduler, self.ledger, self.root / "checkpoints")
        self.enqueue(self.wan_nodes_for("a cat"), ["preview"])
        self.assertTrue(self.run_round(8180)[1])
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())

        self.provider.video_failures = 8
        with patch.object(wan_nodes, "DOWNLOAD_DELAYS", (0, 0, 0)), patch.object(wan_workflow, "DOWNLOAD_WAIT_SECONDS", 0):
            self.assertTrue(self.run_round(8181)[1])
            self.assertEqual(1, self.dispatcher.resume_ready())
            broken, _ = self.run_round(8181)
        self.assertFalse(broken.success)
        self.assertEqual("failed", self.scheduler.get_job("parent")["status"])
        self.assertEqual([], list(self.output.rglob("*.mp4")), "no partial file is published")
        row = retry.record_failure("parent", broken.status_messages)
        self.assertEqual(delivery.RETRYABLE, row["state"], broken.status_messages)

        retry.retry("parent", "alice")
        fixed, _ = self.run_round(8182)

        self.assertTrue(fixed.success, fixed.status_messages)
        self.assertEqual(1, self.provider.posts, "retrying the download must not generate again")
        self.assertEqual(9, self.provider.downloads)
        self.assert_valid_video(self.delivered_file(fixed))
        retry.record_success("parent")
        self.assertEqual(delivery.DELIVERED, retry.get("parent")["state"])


if __name__ == "__main__":
    unittest.main()
