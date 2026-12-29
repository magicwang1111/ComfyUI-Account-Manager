"""The two-segment Seedance workflow through the real executor, plugin and hook.

Run with the ComfyUI Python environment. Nothing is billed: the real Seedance
plugin client talks to ``fake_ark.FakeArk``, which counts every POST, query
and download and serves real MP4 files. Asset creation and upload go through
the real plugin nodes with a counting stand-in for the asset client.

The prompt mirrors D:/Comfyui-workflow/20261201短剧带货/
20261201_一句话成片_Seedance2.5_60s.json with its subgraph expanded:

    Agent 19 -> Split 21 -> prompt prefixes 25 / 31
    two subgraph instances 27, 28: 4 x Create Asset Group + 4 x Upload Asset
    Seedance 2.5 Omni 29, 33 (eight shared asset inputs, same order)
    -> Seedance Preview Video 30, 34 -> Concat Video Files 35

Image loading and resizing are replaced by eight distinct test images; the
Agent worker is replaced by completing its task in the store, as in
test_wan_end_to_end.
"""

import copy
import importlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import closing
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
AM_ROOT = TESTS.parent
COMFY_ROOT = AM_ROOT.parents[1]
SEEDANCE_DIR = Path(os.environ.get("ACCOUNT_MANAGER_SEEDANCE_PLUGIN_DIR") or AM_ROOT.parent / "ComfyUI-Seedance")
sys.path.insert(0, str(COMFY_ROOT))
# The fake provider is local; a system proxy (Windows reads it from the
# registry) would turn "connection refused" into a proxy 502.
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
sys.path.insert(0, str(TESTS))

from comfy.cli_args import args  # noqa: E402

args.cpu = True

import av  # noqa: E402
import execution  # noqa: E402
import folder_paths  # noqa: E402
import nodes as core_nodes  # noqa: E402
import numpy as np  # noqa: E402
import torch  # noqa: E402

from fake_ark import FakeArk  # noqa: E402


def package(name, path):
    module = types.ModuleType(name)
    module.__path__ = [str(path)]
    sys.modules[name] = module


package("sd_am", AM_ROOT / "utils")
from sd_am import checkpoint as checkpoint_api, executor_compat
executor_compat.install()
package("sd_llm", COMFY_ROOT / "custom_nodes" / "ComfyUI-LLM")
Scheduler = importlib.import_module("sd_am.scheduler_store").SchedulerStore
AgentStore = importlib.import_module("sd_am.agent_tasks").AgentTaskStore
AgentRoutes = importlib.import_module("sd_am.agent_task_routes").AgentTaskRoutes
AgentWorkflow = importlib.import_module("sd_am.agent_workflow").AgentWorkflow
wan_workflow = importlib.import_module("sd_am.wan_workflow")
seedance_workflow = importlib.import_module("sd_am.seedance_workflow")
seedance_adapter = importlib.import_module("sd_am.seedance_adapter")
CloudCallStore = importlib.import_module("sd_am.cloud_calls").CloudCallStore
CloudPoller = importlib.import_module("sd_am.cloud_poller").CloudPoller
Storage = importlib.import_module("sd_am.checkpoint_storage").CheckpointStorage
Registry = importlib.import_module("sd_am.checkpoint_registry").CheckpointRegistry
delivery = importlib.import_module("sd_am.delivery_retry")
llm = importlib.import_module("sd_llm.nodes")

if (SEEDANCE_DIR / "py" / "nodes.py").is_file():
    spec = importlib.util.spec_from_file_location(
        "seedance_e2e", SEEDANCE_DIR / "py" / "__init__.py",
        submodule_search_locations=[str(SEEDANCE_DIR / "py")],
    )
    seedance_package = importlib.util.module_from_spec(spec)
    sys.modules["seedance_e2e"] = seedance_package
    spec.loader.exec_module(seedance_package)
    seedance_nodes = sys.modules["seedance_e2e.nodes"]
else:  # pragma: no cover - depends on the checkout
    seedance_package = seedance_nodes = None

OMNI = "ComfyUI-Seedance 2.5 Omni-to-Video"
PREVIEW = "ComfyUI-Seedance Preview Video"
GROUP = "ComfyUI-Seedance Create Asset Group"
UPLOAD = "ComfyUI-Seedance Upload Asset"
SPLIT = "ComfyUI-LLM Split Segments"
CONCAT = "ComfyUI-LLM Concat Video Files"
AGENT = "ComfyUI-LLM Agent SDK"

SEGMENT_TEXT = "【第1段提示词】\nSEG-ONE 第一段：开场\n【第2段提示词】\nSEG-TWO 第二段：收尾\n【剪辑说明】\n顺接"


def clip(color, tone, width=64, height=48, seconds=1):
    """A short MP4 with a solid colour and a sine tone, to tell segments apart."""
    buffer = io.BytesIO()
    with av.open(buffer, mode="w", format="mp4") as container:
        video = container.add_stream("libx264" if "libx264" in av.codecs_available else "mpeg4", rate=8)
        video.width, video.height, video.pix_fmt = width, height, "yuv420p"
        audio = container.add_stream("aac", rate=16000)
        audio.layout = "mono"
        pixels = np.full((height, width, 3), color, dtype=np.uint8)
        for index in range(8 * seconds):
            frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
            for packet in video.encode(frame):
                container.mux(packet)
        samples = np.sin(2 * np.pi * tone * np.arange(16000 * seconds) / 16000).astype(np.float32)
        for start in range(0, len(samples), 1024):
            chunk = samples[start:start + 1024]
            if len(chunk) < 1024:
                chunk = np.pad(chunk, (0, 1024 - len(chunk)))
            frame = av.AudioFrame.from_ndarray(chunk.reshape(1, -1), format="flt", layout="mono")
            frame.sample_rate = 16000
            frame.pts = start
            frame.time_base = Fraction(1, 16000)
            for packet in audio.encode(frame):
                container.mux(packet)
        for stream in (video, audio):
            for packet in stream.encode():
                container.mux(packet)
    return buffer.getvalue()


RED = (220, 20, 20)
BLUE = (20, 20, 220)
VIDEO_ONE = clip(RED, 440)
VIDEO_TWO = clip(BLUE, 880)


class TestImage:
    """Stands in for LoadImage + ImageResizeKJv2: eight distinct images."""

    RETURN_TYPES = ("IMAGE",)
    FUNCTION = "run"
    calls = 0

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"index": ("INT", {"default": 0})}}

    def run(self, index):
        type(self).calls += 1
        return (torch.full((1, 8, 8, 3), index / 10.0),)


class Prefix:
    """Stands in for the StringConcatenate prefix nodes 25 / 31."""

    RETURN_TYPES = ("STRING",)
    FUNCTION = "run"

    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"string_a": ("STRING",), "string_b": ("STRING",)}}

    def run(self, string_a, string_b):
        return (f"{string_a}{string_b}",)


class FakeAssets:
    """Counting stand-in for the Seedance asset client; every write is a side effect."""

    def __init__(self):
        self.lock = threading.Lock()
        self.groups = []
        self.assets = []
        self.reads = 0

    def __call__(self):
        return self

    def close(self):
        pass

    def create_asset_group(self, name, description, group_type, project_name):
        with self.lock:
            self.groups.append(name)
            return {"Id": f"group-{len(self.groups)}"}

    def create_asset(self, group_id, source_url, asset_type, project_name, name):
        with self.lock:
            self.assets.append((group_id, source_url))
            return {"Id": f"asset-{len(self.assets)}"}

    def wait_for_asset_active(self, asset_id, project_name="default", newly_created=False):
        return {"Status": "Active", "URL": f"https://assets.example/{asset_id}.png"}

    def get_asset(self, asset_id, project_name="default"):
        with self.lock:
            self.reads += 1
        return {"Id": asset_id, "AssetType": "Image", "Status": "Active"}


def run_asset(root, kind, *, interrupt):
    checkpoint = wan_workflow.WorkflowCheckpoint(root, "asset-test")
    hook = object.__new__(seedance_workflow.SeedanceWorkflow)
    hook.enabled = True
    hook._context = lambda: ("asset-test", kind, 0, checkpoint)
    assets = FakeAssets()

    def create(**kwargs):
        with (Path(root) / kind).open("a") as log:
            log.write("X")
        if interrupt and kind != "activation":
            os._exit(17)
        return {"Id": "saved-id"}

    assets.create_asset_group = assets.create_asset = create
    if interrupt and kind == "activation":
        assets.wait_for_asset_active = lambda *args, **kwargs: os._exit(17)
    with patch.object(seedance_nodes, "_workflow_hook", return_value=hook), patch.object(
        seedance_nodes, "_create_asset_client", return_value=assets
    ):
        if kind == "group":
            return seedance_nodes._build_asset_group_result("name", "", "project", "AIGC")
        return seedance_nodes._build_asset_upload_result(
            "group", "Image", "https://example.com/a.png", "project", "", True,
        )


class Server:
    def __init__(self):
        self.client_id = "test"
        self.last_node_id = None
        self.events = []

    def send_sync(self, event, data, sid=None):
        self.events.append((event, data))


@unittest.skipUnless(seedance_nodes is not None, "Seedance plugin checkout not found")
class SeedanceEndToEndTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "output"
        self.output.mkdir()
        database = str(self.root / "scheduler.sqlite3")
        self.scheduler = Scheduler(database, max_concurrent_jobs_per_user=4)
        self.agents = AgentStore(self.root / "agents.sqlite3")
        owners = {}
        self.owners = owners
        sessions = types.SimpleNamespace(
            _local_owner=lambda prompt_id: owners.get(prompt_id, "alice"),
            users_db=types.SimpleNamespace(get_user=lambda **kw: ("alice", {"username": "alice"})),
        )
        self.server = Server()
        routes = AgentRoutes(self.agents, sessions, None, self.scheduler, self.server)
        self.checkpoints = self.root / "checkpoints"
        self.storage = Storage(self.scheduler, self.checkpoints, self.agents.path,
                               str(self.root / "history.sqlite3"), self.output)
        self.scheduler.disk_budget = self.storage
        self.registry = Registry(database)

        self.ark = FakeArk().__enter__()
        self.addCleanup(self.ark.__exit__)
        self.ark.markers = {"SEG-ONE": VIDEO_ONE, "SEG-TWO": VIDEO_TWO}
        self.ledger = CloudCallStore(database)
        self.adapter = seedance_adapter.SeedanceAdapter(self.ledger, plugin_dir=str(SEEDANCE_DIR),
                                                        lease_owner="e2e-seedance")
        client_module = self.adapter._package.client
        base_url = self.ark.base_url
        self.adapter._client = lambda: client_module.Client("e2e", timeout=10, base_url=base_url,
                                                            poll_interval=0.05)
        self.adapter._account_ref = lambda: "e2e-account"
        self.adapter._next_poll = lambda call: 0
        self.poller = CloudPoller(self.ledger, self.adapter, providers=seedance_adapter.PROVIDERS)

        self.agent_workflow = AgentWorkflow(routes, self.checkpoints)
        self.agent_workflow.registry = self.registry
        self.seedance = seedance_workflow.SeedanceWorkflow(
            routes, self.checkpoints, ledger=self.ledger, adapter=self.adapter, registry=self.registry)
        self.dispatcher = wan_workflow.WorkflowDispatcher([self.agent_workflow, self.seedance],
                                                          resume_interval=0)
        self.assets = FakeAssets()
        self.uploads = []

        def upload(image):
            self.uploads.append(float(image.flatten()[0]))
            return f"https://upload.example/{len(self.uploads)}.png"

        self.addCleanup(patch.stopall)
        patch.object(checkpoint_api, "_factory", self.dispatcher.checkpoint).start()
        self.hook = patch.object(seedance_nodes, "_workflow_hook", return_value=self.seedance)
        self.hook.start()
        patch.object(seedance_nodes, "_load_json_config", return_value={
            "api_provider": "ark", "api_key": "e2e", "base_url": base_url,
            "poll_interval": 0.05, "request_timeout": 10,
            "asset_project_name": "e2e",
        }).start()
        patch.object(seedance_nodes, "_create_asset_client", self.assets).start()
        patch.object(seedance_nodes, "_upload_image_for_asset", side_effect=upload).start()
        patch.object(folder_paths, "get_output_directory", return_value=str(self.output)).start()
        patch.object(llm, "_agent_workflow", return_value=self.agent_workflow).start()
        patch.object(llm, "_send_agent_progress").start()
        patch.object(llm, "load_config", return_value={"allowed_output_roots": [str(self.root)]}).start()
        patch.object(llm, "resolve_runtime_config", return_value={"timeout": 10}).start()
        patch.object(llm, "AgentWorkerClient").start()
        patch.dict(core_nodes.NODE_CLASS_MAPPINGS, {
            **seedance_package.NODE_CLASS_MAPPINGS,
            AGENT: llm.AgentSDKNode,
            SPLIT: llm.NODE_CLASS_MAPPINGS[SPLIT],
            CONCAT: llm.NODE_CLASS_MAPPINGS[CONCAT],
            "E2EImage": TestImage, "E2EPrefix": Prefix,
        }).start()
        TestImage.calls = 0

    # -- prompt ---------------------------------------------------------------

    def subgraph(self, instance, first_image):
        """One expanded instance of the asset subgraph: 4 groups, 4 uploads."""
        nodes, uris = {}, []
        for slot, (group, upload) in enumerate((("45", "43"), ("46", "47"), ("50", "49"), ("56", "57"))):
            group_id, upload_id = f"{instance}:{group}", f"{instance}:{upload}"
            nodes[group_id] = {"class_type": GROUP, "inputs": {
                "name": "virtual_person_group", "description": "AIGC virtual person references",
                "project_name": "e2e", "group_type": "AIGC",
            }}
            nodes[upload_id] = {"class_type": UPLOAD, "inputs": {
                "group_id": [group_id, 0], "asset_type": "Image", "source_url": "",
                "project_name": "e2e", "name": str(slot + 1), "wait_for_active": True,
                "image": [str(first_image + slot), 0],
            }}
            uris.append([upload_id, 0])
        return nodes, uris

    def omni(self, prompt_link, assets):
        inputs = {
            "model": "doubao-seedance-2-5-260628", "omni_reference_task_type": "auto",
            "prompt": prompt_link, "resolution": "720p", "duration": "30", "ratio": "9:16",
            "generate_audio": "开启", "watermark": False,
        }
        for index, link in enumerate(assets, start=1):
            inputs[f"asset_{index:02d}"] = link
        return {"class_type": OMNI, "inputs": inputs}

    def workflow(self):
        prompt = {str(i): {"class_type": "E2EImage", "inputs": {"index": i}} for i in range(1, 9)}
        prompt["19"] = {"class_type": AGENT, "inputs": {
            "prompt": "一句话成片", "agent_model": "gpt-6-astra", "skill_override": "auto",
            "image_model": "gpt-image-2", "thinking_level": "high", "output_dir": str(self.root),
            "max_agent_turns": 12, "publish_to_oss": False, "images": ["1", 0],
        }}
        prompt["21"] = {"class_type": SPLIT, "inputs": {"text": ["19", 1]}}
        prompt["25"] = {"class_type": "E2EPrefix", "inputs": {"string_a": "竖屏短剧，", "string_b": ["21", 0]}}
        prompt["31"] = {"class_type": "E2EPrefix", "inputs": {"string_a": "竖屏短剧，", "string_b": ["21", 1]}}
        first, first_uris = self.subgraph("27", 1)
        second, second_uris = self.subgraph("28", 5)
        prompt.update(first)
        prompt.update(second)
        assets = first_uris + second_uris
        prompt["29"] = self.omni(["25", 0], assets)
        prompt["33"] = self.omni(["31", 0], assets)
        prompt["30"] = {"class_type": PREVIEW, "inputs": {"video_url": ["29", 0]}}
        prompt["34"] = {"class_type": PREVIEW, "inputs": {"video_url": ["33", 0]}}
        prompt["35"] = {"class_type": CONCAT, "inputs": {
            "video_1": ["30", 0], "video_2": ["34", 0], "filename_prefix": "video/Drama60s"}}
        return prompt

    # -- helpers --------------------------------------------------------------

    def enqueue(self, prompt_id="parent", owner="alice"):
        self.owners[prompt_id] = owner
        self.scheduler.enqueue((0, prompt_id, self.workflow(), {"client_id": "test"},
                                ["30", "34", "35"], {}), owner, 8180)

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

    def complete_agent(self, text=SEGMENT_TEXT):
        task = self.agents.claim()
        self.assertIsNotNone(task)
        self.agents.update(task["id"], task["lease"], state="completed",
                           result={"text": text, "cost": "$0", "artifacts": []})
        self.agent_workflow.last_reconcile = 0
        self.agent_workflow.reconcile()

    def task_of(self, node_id, prompt_id="parent"):
        calls = [c for c in self.ledger.by_prompt(prompt_id) if c["node_id"] == node_id]
        self.assertEqual(1, len(calls), calls)
        return calls[0]["provider_task_id"]

    def to_waiting_for_video(self, prompt_id="parent"):
        """Round 1 waits for the Agent, round 2 hands both segments to Ark."""
        self.enqueue(prompt_id)
        first, waiting = self.run_round(8180, prompt_id)
        self.assertTrue(first.success, first.status_messages)
        self.assertTrue(waiting)
        self.assertEqual(0, self.ark.posts, "Seedance depends on the Agent text")
        self.complete_agent()
        self.assertEqual(1, self.dispatcher.resume_ready())
        second, waiting = self.run_round(8181, prompt_id)
        self.assertTrue(second.success, second.status_messages)
        self.assertTrue(waiting, "the worker must be released while Ark works")
        return second

    def image_of(self, asset_uri):
        """Which test image an asset URI was created from."""
        asset_index = int(asset_uri.rsplit("-", 1)[1])
        upload_url = self.assets.assets[asset_index - 1][1]
        upload_index = int(upload_url.rsplit("/", 1)[1].split(".")[0])
        return round(self.uploads[upload_index - 1] * 10)

    def final_video(self, executor):
        images = executor.history_result["outputs"]["35"]["images"]
        self.assertEqual(1, len(images))
        path = self.output / images[0]["subfolder"] / images[0]["filename"]
        self.assertTrue(path.is_file(), path)
        return path

    def assert_segments_in_order(self, path, seconds=1):
        """First half red with a 440 Hz track, second half blue with 880 Hz."""
        with av.open(str(path)) as container:
            frames = [frame.to_ndarray(format="rgb24")[0, 0].copy() for frame in container.decode(video=0)]
        with av.open(str(path)) as container:
            self.assertTrue(container.streams.audio, "the joined file keeps the audio track")
            samples = np.concatenate([frame.to_ndarray().reshape(-1) for frame in container.decode(audio=0)])
        self.assertEqual(16 * seconds, len(frames))
        self.assertGreater(frames[0][0], frames[0][2], "segment 1 (red) first")
        self.assertGreater(frames[-1][2], frames[-1][0], "segment 2 (blue) last")
        half = len(samples) // 2
        crossings = [int(np.sum(np.abs(np.diff(np.sign(part))) > 0)) for part in (samples[:half], samples[half:])]
        self.assertGreater(crossings[1], crossings[0] * 1.5, "the 880 Hz track follows the 440 Hz one")

    def assert_side_effects_once(self):
        # The eight Create Asset Group nodes have identical inputs, so the
        # executor's cache runs one of them per execution; the sync baseline
        # measures the same 1. Uploads differ per image and run 8 times.
        self.assertEqual(1, len(self.assets.groups), "one asset group, never recreated")
        self.assertEqual(8, len(self.assets.assets), "8 asset uploads, never repeated")
        self.assertEqual(8, len(self.uploads), "8 image uploads, never repeated")
        self.assertEqual(8, TestImage.calls, "upstream images ran once across rounds")

    def test_interrupted_asset_writes_are_not_repeated(self):
        for kind in ("group", "upload", "activation"):
            with self.subTest(kind=kind):
                child = subprocess.run([
                    sys.executable, "-c",
                    "import sys, test_seedance_end_to_end as t; t.run_asset(*sys.argv[1:], interrupt=True)",
                    str(self.root), kind,
                ], cwd=TESTS, capture_output=True, timeout=120)
                self.assertEqual(17, child.returncode, child.stderr)
                if kind == "activation":
                    result = run_asset(self.root, kind, interrupt=False)
                    self.assertEqual("saved-id", result["result"][2])
                else:
                    with self.assertRaisesRegex(ValueError, "待核对"):
                        run_asset(self.root, kind, interrupt=False)
                self.assertEqual("X", (self.root / kind).read_text())

        wan_workflow.WorkflowCheckpoint.discard(self.root, "asset-test")

    # -- A: synchronous baseline ---------------------------------------------

    def test_sync_baseline_two_posts_eight_assets_and_ordered_join(self):
        self.hook.stop()
        patch.object(seedance_nodes, "_workflow_hook", return_value=None).start()
        self.ark.default_status = "succeeded"
        self.enqueue()
        first, waiting = self.run_round(8180)
        self.assertTrue(waiting)
        self.complete_agent()
        self.assertEqual(1, self.dispatcher.resume_ready())
        final, waiting = self.run_round(8181)
        self.assertTrue(final.success, final.status_messages)
        self.assertFalse(waiting)
        self.assertEqual(2, self.ark.posts)
        self.assertEqual([], self.ledger.by_prompt("parent"), "the sync path writes no ledger rows")
        self.assert_side_effects_once()
        self.assert_segments_in_order(self.final_video(final))

    # -- B-G, T01, T02: async, both segments in flight, reverse completion ----

    def test_two_720p_segments_deliver_a_minute_with_audio(self):
        self.ark.markers = {"SEG-ONE": clip(RED, 440, 720, 1280, 30), "SEG-TWO": clip(BLUE, 880, 720, 1280, 30)}
        self.to_waiting_for_video()
        for node in ("33", "29"):
            self.ark.finish(self.task_of(node))
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())
        final, waiting = self.run_round(8182)
        self.assertTrue(final.success, final.status_messages)
        self.assertFalse(waiting)
        path = self.final_video(final)
        with av.open(str(path)) as container:
            video = container.streams.video[0]
            self.assertEqual((720, 1280), (video.width, video.height))
            self.assertAlmostEqual(60, float(video.duration * video.time_base), delta=0.25)
        self.assert_segments_in_order(path, seconds=30)
        self.assertEqual(2, self.ark.posts)
        self.assertEqual([], list(self.output.rglob("*.part")))

    def test_two_segments_overlap_finish_in_reverse_and_join_in_script_order(self):
        self.to_waiting_for_video()
        self.assertEqual(2, self.ark.posts, "both segments submitted in the same round")
        calls = self.ledger.by_prompt("parent")
        self.assertEqual({"29", "33"}, {c["node_id"] for c in calls})
        self.assertTrue(all(c["state"] == "polling" for c in calls), "both in flight at once")
        self.assertEqual(["seedance_ark"] * 2, [c["provider"] for c in calls])
        payloads = {json.dumps(p, ensure_ascii=False) for p in self.ark.payloads}
        self.assertTrue(any("SEG-ONE" in p for p in payloads) and any("SEG-TWO" in p for p in payloads))
        for payload in self.ark.payloads:
            refs = [item.get("image_url", {}).get("url") for item in payload["content"]
                    if item.get("type") == "image_url"]
            self.assertEqual([1, 2, 3, 4, 5, 6, 7, 8], [self.image_of(ref) for ref in refs],
                             "the same 8 assets, in input order asset_01..asset_08")

        # Segment 2 finishes first; segment 1 is still running.
        self.ark.finish(self.task_of("33"))
        self.poller.run_once()
        self.assertEqual(0, self.dispatcher.resume_ready(), "segment 1 still running")
        self.ark.finish(self.task_of("29"))
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())
        self.assertEqual(0, self.dispatcher.resume_ready(), "resumes once")

        final, waiting = self.run_round(8182)
        self.assertTrue(final.success, final.status_messages)
        self.assertFalse(waiting)
        self.assertEqual(2, self.ark.posts, "resume and download never pay again")
        self.assertEqual({self.task_of("29"): 1, self.task_of("33"): 1}, self.ark.downloads)
        self.assertEqual(1, len(self.agents.workflow_tasks("parent")), "one Agent task")
        self.assert_side_effects_once()
        self.assert_segments_in_order(self.final_video(final))
        self.assertIn("seedance_cost", final.history_result["outputs"]["29"])
        self.assertEqual("completed", self.scheduler.get_job("parent")["status"])
        self.assertEqual([], list(self.output.rglob("*.part")), "no partial downloads left")

    def test_an_independent_prompt_pays_for_itself_and_reuses_nothing(self):
        self.to_waiting_for_video("parent")
        self.ark.default_status = "succeeded"
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())
        self.assertTrue(self.run_round(8182)[0].success)

        TestImage.calls = 0
        self.enqueue("other", owner="bob")
        self.assertTrue(self.run_round(8183, "other")[1])
        self.complete_agent()
        self.assertEqual(1, self.dispatcher.resume_ready())
        self.assertTrue(self.run_round(8184, "other")[1])
        self.assertEqual(4, self.ark.posts, "a second prompt is a second pair of paid calls")
        other = self.ledger.by_prompt("other")
        self.assertEqual({"bob"}, {c["owner_id"] for c in other})
        self.assertFalse({c["provider_task_id"] for c in other} & {c["provider_task_id"]
                                                                    for c in self.ledger.by_prompt("parent")})
        self.assertEqual(2, len(self.assets.groups), "each prompt creates its own asset group")
        self.assertEqual(16, len(self.assets.assets), "and its own eight assets")

    # -- T05: checkpoint lost, failure of one branch ---------------------------

    def test_a_lost_manifest_stops_instead_of_recreating_assets_or_paying(self):
        self.to_waiting_for_video()
        self.ark.default_status = "succeeded"
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())
        manifests = list(self.checkpoints.rglob("manifest.json"))
        self.assertEqual(1, len(manifests))
        manifests[0].unlink()

        broken, _ = self.run_round(8182)
        self.assertFalse(broken.success)
        error = [data for event, data in broken.status_messages if event == "execution_error"][0]
        self.assertIn("检查点", error["exception_message"])
        self.assertEqual(2, self.ark.posts)
        self.assert_side_effects_once()

    def test_one_failed_segment_waits_for_the_other_and_keeps_its_result(self):
        self.to_waiting_for_video()
        self.ark.finish(self.task_of("33"), "failed")
        self.poller.run_once()
        self.assertEqual(0, self.dispatcher.resume_ready(), "policy: wait for every call of the round")
        self.ark.finish(self.task_of("29"))
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())

        final, _ = self.run_round(8182)
        self.assertFalse(final.success)
        error = [data for event, data in final.status_messages if event == "execution_error"][0]
        self.assertEqual("33", error["node_id"])
        self.assertIn("rejected by review", error["exception_message"])
        states = {c["node_id"]: c["state"] for c in self.ledger.by_prompt("parent")}
        self.assertEqual({"29": "succeeded", "33": "failed"}, states, "segment 1 stays in the ledger")
        self.assertEqual(2, self.ark.posts)

    # -- T07: download failure is retried without a new POST ------------------

    def test_a_failed_download_is_retried_without_generating_again(self):
        retry = delivery.DeliveryRetry(self.scheduler, self.ledger, self.checkpoints)
        self.to_waiting_for_video()
        self.ark.default_status = "succeeded"
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())

        self.ark.download_errors = [500]
        broken, _ = self.run_round(8182)
        self.assertFalse(broken.success)
        self.assertEqual("failed", self.scheduler.get_job("parent")["status"])
        self.assertEqual([], list(self.output.rglob("*.part")), "no partial file left behind")
        row = retry.record_failure("parent", broken.status_messages)
        self.assertIsNotNone(row, broken.status_messages)
        self.assertEqual(delivery.RETRYABLE, row["state"])

        retry.retry("parent", "alice")
        fixed, _ = self.run_round(8183)
        self.assertTrue(fixed.success, fixed.status_messages)
        self.assertEqual(2, self.ark.posts, "retrying the download must not generate again")
        self.assert_side_effects_once()
        self.assert_segments_in_order(self.final_video(fixed))

    def test_a_failed_join_is_retried_from_the_downloaded_clips(self):
        retry = delivery.DeliveryRetry(self.scheduler, self.ledger, self.checkpoints)
        self.to_waiting_for_video()
        self.ark.default_status = "succeeded"
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())

        concat = llm.NODE_CLASS_MAPPINGS[CONCAT]
        with patch.object(concat, "concat", side_effect=RuntimeError("ffmpeg crashed")):
            broken, _ = self.run_round(8182)
        self.assertFalse(broken.success)
        downloads = dict(self.ark.downloads)
        self.assertIsNotNone(retry.record_failure("parent", broken.status_messages))
        retry.retry("parent", "alice")
        fixed, _ = self.run_round(8183)
        self.assertTrue(fixed.success, fixed.status_messages)
        self.assertEqual(2, self.ark.posts)
        self.assertEqual(downloads, self.ark.downloads, "the saved clips are reused, not downloaded again")
        self.assert_segments_in_order(self.final_video(fixed))

    # -- T08: disk budget ------------------------------------------------------

    def test_no_paid_request_while_the_disk_budget_is_exhausted(self):
        self.enqueue()
        self.assertTrue(self.run_round(8180)[1])
        self.complete_agent()
        self.assertEqual(1, self.dispatcher.resume_ready())
        def short_of_disk(prompt_id):
            # What the real budget does when free space is below the reserve.
            with closing(self.scheduler._connect()) as db:
                db.execute("UPDATE scheduler_jobs SET disk_wait='disk' WHERE prompt_id=?", (prompt_id,))
            return False

        with patch.object(self.storage, "before_submit", side_effect=short_of_disk):
            _, waiting = self.run_round(8181)
            self.assertTrue(waiting)
            self.assertEqual(0, self.ark.posts, "nothing is paid for while disk is short")
            self.assertEqual(0, self.dispatcher.resume_ready(), "still short of disk")
        self.assertEqual(1, self.dispatcher.resume_ready(), "space came back")
        _, waiting = self.run_round(8182)
        self.assertTrue(waiting)
        self.assertEqual(2, self.ark.posts)

    # -- E: an instance without the Seedance hook must not resume the prompt ---

    def test_a_resume_on_an_instance_without_the_hook_fails_instead_of_paying(self):
        self.to_waiting_for_video()
        self.ark.default_status = "succeeded"
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())
        # The other instance has only the Agent hook: Seedance switched off.
        other = wan_workflow.WorkflowDispatcher([self.agent_workflow], ledger=self.ledger)
        self.hook.stop()
        patch.object(seedance_nodes, "_workflow_hook", return_value=None).start()
        with patch.object(checkpoint_api, "_factory", other.checkpoint):
            refused, _ = self.run_round(8189)
        self.assertFalse(refused.success)
        error = [data for event, data in refused.status_messages if event == "execution_error"][0]
        self.assertIn("seedance_ark", error["exception_message"])
        self.assertEqual(2, self.ark.posts, "never paid again on the wrong instance")
        self.assert_side_effects_once()

    # -- T09: one ledger row per owner, account switch -------------------------

    def test_a_changed_account_keeps_polling_with_the_original_one(self):
        self.to_waiting_for_video()
        self.ark.default_status = "succeeded"
        self.adapter._account_ref = lambda: "another-account"
        self.poller.run_once()
        self.assertEqual({}, self.ark.queries, "never queried with other credentials")
        self.assertTrue(all(c["state"] == "polling" for c in self.ledger.by_prompt("parent")))
        self.assertEqual(0, self.dispatcher.resume_ready())
        self.adapter._account_ref = lambda: "e2e-account"
        with closing(self.ledger._connect()) as db:
            db.execute("UPDATE scheduler_cloud_calls SET next_poll_at = 0")
        self.poller.run_once()
        self.assertEqual(1, self.dispatcher.resume_ready())


if __name__ == "__main__":
    unittest.main()
