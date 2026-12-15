"""Capacity test against a simulated provider (batch 4). Never calls a real API.

Run with the ComfyUI Python environment on a test machine, not a production
server:

    python tools/load_test.py run --out load-report.json

The coordinator starts a simulated OPC provider, then N worker processes.
Each worker is a real ComfyUI PromptExecutor with the real Account Manager
pieces: scheduler claim, checkpoints and disk budget, the Wan hook, cloud call
ledger, cloud poller and the resume coordinator, exactly as an instance wires
them. Workers write one JSON line per claim so the coordinator can compute
worker occupancy, queue waits and delivery times.

The simulated provider derives each task's duration from ``lat=<seconds>`` in
the prompt text, can cap how many tasks it processes at once, and can hold
all tasks until released, to produce a concentrated return.
"""

import argparse
import copy
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import types
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

AM_ROOT = Path(__file__).resolve().parents[1]
COMFY_ROOT = AM_ROOT.parents[1]
WAN_DIR = Path(os.environ.get("ACCOUNT_MANAGER_WAN_PLUGIN_DIR") or AM_ROOT.parent / "ComfyUI-Wan3.0-API")
SEEDANCE_DIR = Path(os.environ.get("ACCOUNT_MANAGER_SEEDANCE_PLUGIN_DIR") or AM_ROOT.parent / "ComfyUI-Seedance")
ARK_TASKS = "/ark/contents/generations/tasks"
OWNER_PREFIX = "load-user-"

# -- simulated provider -----------------------------------------------------------


class SimProvider:
    """OPC-compatible endpoints with controllable timing and full accounting."""

    def __init__(self, capacity=0, video=b""):
        self.capacity = int(capacity)  # 0 = unlimited concurrent processing
        self.video = video
        self.hold = threading.Event()
        self.hold.set()  # set = not holding
        self.lock = threading.Lock()
        self.tasks = {}  # task_id -> dict
        self.posts = []  # (time, prompt text)
        self.downloads = 0
        self.queries = 0
        self.max_processing = 0
        self.max_accepted = 0
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, status, body, content_type="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                text = json.dumps(payload, ensure_ascii=False)
                match = re.search(r"lat=(\d+(?:\.\d+)?)", text)
                ark = self.path == ARK_TASKS
                with provider.lock:
                    task_id = f"{'cgt' if ark else 'sim'}-{len(provider.posts) + 1}"
                    provider.posts.append((time.time(), text))
                    provider.tasks[task_id] = {"accepted": time.time(), "latency": float(match.group(1)) if match else 10.0,
                                               "started": None, "done": None, "text": text,
                                               "provider": "ark" if ark else "opc"}
                    provider._advance()
                if ark:
                    return self.reply(200, {"id": task_id})
                self.reply(200, {"task_id": task_id, "request_id": task_id})

            def do_GET(self):
                if self.path.startswith("/media/"):
                    task_id = self.path[len("/media/"):].removesuffix(".mp4")
                    with provider.lock:
                        provider.downloads += 1
                    # A per-task marker lets order checks tell videos apart.
                    return self.reply(200, provider.video + f"\0TASK:{task_id:<24}".encode(), "video/mp4")
                task_id = self.path.rsplit("/", 1)[-1]
                with provider.lock:
                    provider._advance()
                    task = provider.tasks.get(task_id)
                    status = "SUCCEEDED" if task and task["done"] else ("RUNNING" if task and task["started"] else "PENDING")
                    if task and task["done"] and "fail=1" in task["text"]:
                        status = "FAILED"
                    provider.queries += 1
                if self.path.startswith(ARK_TASKS + "/"):
                    if task is None:
                        return self.reply(404, {"error": {"code": "NotFound", "message": task_id}})
                    body = {"id": task_id, "status": {"SUCCEEDED": "succeeded", "RUNNING": "running",
                                                      "PENDING": "queued", "FAILED": "failed"}[status]}
                    if status == "SUCCEEDED":
                        body["content"] = {"video_url": f"{provider.base_url}/media/{task_id}.mp4"}
                        body["usage"] = {"total_tokens": 1000}
                    return self.reply(200, body)
                body = {"task_id": task_id, "status": status}
                if status == "SUCCEEDED":
                    body["output"] = {"video_url": f"{provider.base_url}/media/{task_id}.mp4"}
                self.reply(200, body)

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def _advance(self):
        """Move tasks through accepted -> processing -> done (lock held)."""
        now = time.time()
        processing = [t for t in self.tasks.values() if t["started"] and not t["done"]]
        for task in processing:
            if self.hold.is_set() and now - task["started"] >= task["latency"]:
                task["done"] = now
        processing = [t for t in self.tasks.values() if t["started"] and not t["done"]]
        for task in sorted(self.tasks.values(), key=lambda t: t["accepted"]):
            if task["started"]:
                continue
            if self.capacity and len(processing) >= self.capacity:
                break
            task["started"] = now
            processing.append(task)
        accepted = sum(1 for t in self.tasks.values() if not t["done"])
        self.max_processing = max(self.max_processing, len(processing))
        self.max_accepted = max(self.max_accepted, accepted)

    def in_flight(self):
        with self.lock:
            self._advance()
            return [(tid, t) for tid, t in self.tasks.items() if not t["done"]]

    def start(self):
        self.thread.start()
        threading.Thread(target=self._tick, daemon=True).start()
        return self

    def _tick(self):
        while True:
            with self.lock:
                self._advance()
            time.sleep(0.2)

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


# -- worker process ------------------------------------------------------------------

def worker_main(root, port, provider_url, stale_seconds):
    """One ComfyUI worker: the same claim/execute/suspend loop as an instance."""
    root = Path(root)
    os.environ["LOAD_ROOT"] = str(root)
    sys.path.insert(0, str(COMFY_ROOT))
    from comfy.cli_args import args as comfy_args

    comfy_args.cpu = True
    import importlib
    import importlib.util

    import execution
    import folder_paths
    import nodes as core_nodes
    from comfy_execution import checkpoint as checkpoint_api

    def package(name, path):
        module = types.ModuleType(name)
        module.__path__ = [str(path)]
        sys.modules[name] = module

    package("load_am", AM_ROOT / "utils")
    package("load_llm", COMFY_ROOT / "custom_nodes" / "ComfyUI-LLM")
    imp = importlib.import_module
    Scheduler = imp("load_am.scheduler_store").SchedulerStore
    AgentStore = imp("load_am.agent_tasks").AgentTaskStore
    AgentRoutes = imp("load_am.agent_task_routes").AgentTaskRoutes
    AgentWorkflow = imp("load_am.agent_workflow").AgentWorkflow
    wan_workflow = imp("load_am.wan_workflow")
    CloudCallStore = imp("load_am.cloud_calls").CloudCallStore
    WanAdapter = imp("load_am.wan_adapter").WanAdapter
    CloudPoller = imp("load_am.cloud_poller").CloudPoller
    Storage = imp("load_am.checkpoint_storage").CheckpointStorage
    storage_module = sys.modules["load_am.checkpoint_storage"]
    Registry = imp("load_am.checkpoint_registry").CheckpointRegistry
    History = imp("load_am.history_store").HistoryStore
    llm = imp("load_llm.nodes")
    spec = importlib.util.spec_from_file_location("wan3_load", WAN_DIR / "__init__.py",
                                                  submodule_search_locations=[str(WAN_DIR)])
    wan_package = importlib.util.module_from_spec(spec)
    sys.modules["wan3_load"] = wan_package
    spec.loader.exec_module(wan_package)
    wan_nodes = sys.modules["wan3_load.nodes"]
    seedance_workflow = imp("load_am.seedance_workflow")
    SeedanceAdapter = imp("load_am.seedance_adapter").SeedanceAdapter
    seedance_providers = sys.modules["load_am.seedance_adapter"].PROVIDERS
    spec = importlib.util.spec_from_file_location("seedance_load", SEEDANCE_DIR / "py" / "__init__.py",
                                                  submodule_search_locations=[str(SEEDANCE_DIR / "py")])
    seedance_package = importlib.util.module_from_spec(spec)
    sys.modules["seedance_load"] = seedance_package
    spec.loader.exec_module(seedance_package)
    seedance_nodes = sys.modules["seedance_load.nodes"]

    # Disk-full scenarios shrink the free space the budget sees via control.json.
    real_usage = shutil.disk_usage

    def disk_usage(path):
        usage = real_usage(path)
        try:
            hidden = int(json.loads((root / "control.json").read_text())["hide_free_bytes"])
        except (OSError, ValueError, KeyError):
            hidden = 0
        return type(usage)(usage.total, usage.used + hidden, max(0, usage.free - hidden))

    storage_module.shutil = types.SimpleNamespace(disk_usage=disk_usage)

    database = str(root / "scheduler.sqlite3")
    scheduler = Scheduler(database, max_concurrent_jobs_per_user=2)
    agents = AgentStore(root / "agents.sqlite3")
    sessions = types.SimpleNamespace(
        _local_owner=lambda prompt_id: scheduler.get_job(prompt_id)["owner_id"],
        users_db=types.SimpleNamespace(get_user=lambda **kw: (kw.get("user_id"), {"username": kw.get("user_id")})),
    )

    class Server:
        client_id = "load"
        last_node_id = None

        def send_sync(self, *args, **kwargs):
            pass

    server = Server()
    server.port = port
    routes = AgentRoutes(agents, sessions, None, scheduler, server)
    checkpoints = root / "checkpoints"
    storage = Storage(scheduler, checkpoints, agents.path, str(root / "history.sqlite3"), root / "output")
    scheduler.disk_budget = storage
    registry = Registry(database)
    history = History(str(root / "history.sqlite3"))
    ledger = CloudCallStore(database, lease_seconds=30)
    adapter = WanAdapter(ledger, plugin_dir=str(WAN_DIR), lease_owner=f"load-{port}")
    opc = adapter._package.module("opc")
    settings = adapter._package.config.OpcConfig(api_key="load", base_url=provider_url, poll_interval=1,
                                                 request_timeout=30, max_wait_seconds=3600)
    adapter.provider = lambda: "opc"
    adapter._client = lambda provider: (opc.OpcClient(settings), settings)
    adapter._account_ref = lambda provider: "load"
    adapter._next_poll = lambda call: time.time() + 1
    sd_adapter = SeedanceAdapter(ledger, plugin_dir=str(SEEDANCE_DIR), lease_owner=f"load-sd-{port}")
    sd_client = sd_adapter._package.client
    ark_url = provider_url + "/ark"
    sd_adapter._client = lambda: sd_client.Client("load", timeout=30, base_url=ark_url)
    sd_adapter._account_ref = lambda: "load"
    sd_adapter._next_poll = lambda call: time.time() + 1
    agent_workflow = AgentWorkflow(routes, checkpoints)
    agent_workflow.registry = registry
    managed = wan_workflow.WAN_NODE_CLASSES + seedance_workflow.SEEDANCE_NODE_CLASSES
    wan = wan_workflow.WanWorkflow(routes, checkpoints, ledger=ledger, adapter=adapter, registry=registry,
                                   managed_classes=managed)
    seedance = seedance_workflow.SeedanceWorkflow(routes, checkpoints, ledger=ledger, adapter=sd_adapter,
                                                  registry=registry, managed_classes=managed)
    dispatcher = wan_workflow.WorkflowDispatcher([agent_workflow, wan, seedance], resume_interval=1)
    checkpoint_api._factory = dispatcher.checkpoint
    wan_nodes._workflow_hook = lambda: wan
    seedance_nodes._workflow_hook = lambda: seedance
    seedance_nodes._load_json_config = lambda: {"api_provider": "ark", "api_key": "load", "base_url": ark_url,
                                                "poll_interval": 1, "request_timeout": 30}
    wan_nodes.load_json_config = lambda *a, **k: {"provider": "opc", "opc_api_key": "load"}
    output = root / "output"
    folder_paths.get_output_directory = lambda: str(output)
    llm._agent_workflow = lambda: agent_workflow
    llm._send_agent_progress = lambda *a, **k: None
    llm.load_config = lambda *a, **k: {"allowed_output_roots": [str(root)]}
    llm.resolve_runtime_config = lambda *a, **k: {"timeout": 10}
    core_nodes.NODE_CLASS_MAPPINGS.update(wan_nodes.NODE_CLASS_MAPPINGS)
    core_nodes.NODE_CLASS_MAPPINGS.update(seedance_package.NODE_CLASS_MAPPINGS)
    core_nodes.NODE_CLASS_MAPPINGS.update(test_node_classes())
    core_nodes.NODE_CLASS_MAPPINGS["ComfyUI-LLM Agent SDK"] = llm.AgentSDKNode

    metrics = open(root / f"metrics-{port}.jsonl", "a", encoding="utf-8")
    metrics_lock = threading.Lock()

    def emit(**event):
        with metrics_lock:
            metrics.write(json.dumps(event) + "\n")
            metrics.flush()

    stop = threading.Event()
    pid = os.getpid()
    import uuid
    epoch = uuid.uuid4().hex
    scheduler.register_worker(port, pid, worker_epoch=epoch, started_at=time.time())
    active = None
    ledger.active_claim = agent_workflow.active_claim = lambda: active
    conflict = imp("load_am.scheduler_store").SuspensionConflict

    def heartbeats():
        while not stop.wait(2):
            try:
                scheduler.heartbeat(port, pid, stale_seconds, worker_epoch=epoch)
            except sqlite3.OperationalError as error:
                emit(kind="lock", where="heartbeat", error=str(error), at=time.time())

    def polling():
        # One poller per provider, as an instance with both switches on.
        pollers = [CloudPoller(ledger, adapter, interval=1, providers=wan_workflow.WanWorkflow.PROVIDERS),
                   CloudPoller(ledger, sd_adapter, interval=1, providers=seedance_providers)]
        while not stop.wait(1):
            try:
                for poller in pollers:
                    poller.run_once()
                dispatcher.resume_ready()
            except sqlite3.OperationalError as error:
                emit(kind="lock", where="poller", error=str(error), at=time.time())

    threading.Thread(target=heartbeats, daemon=True).start()
    threading.Thread(target=polling, daemon=True).start()
    # As in an instance: the collector releases reservations of finished
    # prompts, woken after every completion and on a timer.
    storage.start()
    executor = execution.PromptExecutor(server, cache_type=execution.CacheType.CLASSIC,
                                        cache_args={"ram": 0, "ram_inactive": 0})
    while not (root / "stop").exists():
        try:
            dispatcher.reconcile()
            claim_started = time.time()
            claim = scheduler.claim(port, pid, with_claim=True, worker_epoch=epoch)
        except sqlite3.OperationalError as error:
            emit(kind="lock", where="claim", error=str(error), at=time.time())
            time.sleep(0.2)
            continue
        if claim is None:
            time.sleep(0.2)
            continue
        item, claim_id = claim
        prompt_id = item[1]
        active = (prompt_id, claim_id)
        started = time.time()
        executor.execute(copy.deepcopy(item[2]), prompt_id, item[3], item[4])
        waiting = any(event == "execution_waiting" for event, _ in executor.status_messages)
        if executor.success and waiting:
            try:
                if not dispatcher.suspend(prompt_id, port, claim_id=claim_id):
                    raise RuntimeError("Unmanaged wait")
                outcome = "waiting"
            except conflict:
                outcome = "late"
        else:
            result = dict(executor.history_result or {"outputs": {}, "meta": {}},
                          status={"status_str": "success" if executor.success else "error"}, user_id=item[6])
            history.stage(claim_id, prompt_id, result)
            accepted = scheduler.complete(prompt_id, port, executor.success, claim_id=claim_id,
                                          error=json.dumps(executor.status_messages[-1:], default=str)[:2000])
            outcome = "late"
            if accepted:
                if not executor.success:
                    dispatcher.cancel_staged(prompt_id)
                history.save(prompt_id, result, 1000)
                history.acknowledge(claim_id, prompt_id, item[6])
                storage.notify()
                outcome = "completed" if executor.success else "failed"
        active = None
        emit(kind="claim", prompt_id=prompt_id, port=port, claimed=started, claim_latency=started - claim_started,
             released=time.time(), outcome=outcome)
    stop.set()


def test_node_classes():
    class Sleep:
        RETURN_TYPES = ()
        FUNCTION = "run"
        OUTPUT_NODE = True

        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"seconds": ("FLOAT", {"default": 1.0})}}

        def run(self, seconds):
            time.sleep(seconds)
            return {"ui": {"text": [f"slept {seconds}"]}, "result": ()}

    class Order:
        """Record which provider task each branch's file came from, in input order."""
        RETURN_TYPES = ()
        FUNCTION = "run"
        OUTPUT_NODE = True

        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {"first": ("STRING", {"forceInput": True}),
                                 "second": ("STRING", {"forceInput": True})}}

        def run(self, first, second):
            from comfy_execution.utils import get_executing_context

            tasks = []
            for path in (first, second):
                with open(path, "rb") as handle:
                    handle.seek(-30, os.SEEK_END)
                    tasks.append(handle.read().split(b"TASK:")[-1].decode().strip())
            orders = Path(os.environ["LOAD_ROOT"]) / "orders"
            orders.mkdir(exist_ok=True)
            (orders / f"{get_executing_context().prompt_id}.json").write_text(json.dumps(tasks))
            return {"ui": {"order": tasks}, "result": ()}

    class Source:
        RETURN_TYPES = ("IMAGE",)
        FUNCTION = "run"

        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {}}

        def run(self):
            import torch
            return (torch.ones((1, 6, 8, 3)),)

    return {"LoadSleep": Sleep, "LoadOrder": Order, "LoadSource": Source}


# -- prompts ---------------------------------------------------------------------------

def wan_prompt(latency, label="v"):
    return {
        "wan": {"class_type": "Wan 3.0 API Text To Video", "inputs": {
            "model_version": "3.0", "prompt": f"{label} lat={latency}", "resolution": "480P",
            "aspect_ratio": "16:9", "duration": 5}},
        "preview": {"class_type": "Wan 3.0 API Preview Video", "inputs": {"video_url": ["wan", 0]}},
    }, ["preview"]


def dual_prompt(first_latency, second_latency):
    prompt = {}
    for name, latency in (("a", first_latency), ("b", second_latency)):
        prompt[f"wan_{name}"] = {"class_type": "Wan 3.0 API Text To Video", "inputs": {
            "model_version": "3.0", "prompt": f"branch {name} lat={latency}", "resolution": "480P",
            "aspect_ratio": "16:9", "duration": 5}}
        prompt[f"preview_{name}"] = {"class_type": "Wan 3.0 API Preview Video",
                                     "inputs": {"video_url": [f"wan_{name}", 0]}}
    prompt["order"] = {"class_type": "LoadOrder", "inputs": {"first": ["preview_a", 0], "second": ["preview_b", 0]}}
    return prompt, ["order"]


def seedance_prompt(latency, label="s"):
    """One Seedance 2.5 Omni call with an asset reference, then the plugin's download."""
    return {
        "sd": {"class_type": "ComfyUI-Seedance 2.5 Omni-to-Video", "inputs": {
            "model": "doubao-seedance-2-5-260628", "omni_reference_task_type": "auto",
            "prompt": f"{label} lat={latency}", "resolution": "720p", "duration": "5", "ratio": "9:16",
            "generate_audio": "关闭", "watermark": False,
            # An http image reference: no asset lookup, nothing to upload.
            "video_01": None, "image_01": None, "asset_01": None}},
        "sd_preview": {"class_type": "ComfyUI-Seedance Preview Video", "inputs": {"video_url": ["sd", 0]}},
    }, ["sd_preview"]


def seedance_dual_prompt(first_latency, second_latency):
    """The two-segment shape: two Omni calls, two downloads, one order check."""
    prompt = {}
    for name, latency in (("a", first_latency), ("b", second_latency)):
        single, _ = seedance_prompt(latency, f"segment {name}")
        prompt[f"sd_{name}"] = single["sd"]
        prompt[f"preview_{name}"] = {"class_type": "ComfyUI-Seedance Preview Video",
                                     "inputs": {"video_url": [f"sd_{name}", 0]}}
    prompt["order"] = {"class_type": "LoadOrder", "inputs": {"first": ["preview_a", 0], "second": ["preview_b", 0]}}
    return prompt, ["order"]


def light_prompt(seconds=1.0):
    return {"sleep": {"class_type": "LoadSleep", "inputs": {"seconds": seconds}}}, ["sleep"]


def agent_wan_prompt(root, latency):
    prompt, _ = wan_prompt(latency, "agent")
    prompt["source"] = {"class_type": "LoadSource", "inputs": {}}
    prompt["agent"] = {"class_type": "ComfyUI-LLM Agent SDK", "inputs": {
        "prompt": "write a prompt", "agent_model": "gpt-6-astra", "skill_override": "auto",
        "image_model": "gpt-image-2", "thinking_level": "high", "output_dir": str(root),
        "max_agent_turns": 12, "publish_to_oss": False, "images": ["source", 0]}}
    prompt["wan"]["inputs"]["prompt"] = ["agent", 1]
    return prompt, ["preview"]


# -- coordinator --------------------------------------------------------------------------

class Run:
    def __init__(self, root, workers, provider, stale_seconds=8):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "output").mkdir(exist_ok=True)
        self.provider = provider
        self.stale_seconds = stale_seconds
        self.ports = [8180 + index for index in range(workers)]
        self.processes = {}
        self.samples = []
        self.sequence = 0
        self.submitted = {}  # prompt_id -> (time, owner, kind)
        self.agent_completions = 0
        sys.path.insert(0, str(AM_ROOT / "utils"))
        import importlib.util as util

        def load(name):
            spec = util.spec_from_file_location(f"coord_{name}", AM_ROOT / "utils" / f"{name}.py")
            module = util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module

        self.scheduler = load("scheduler_store").SchedulerStore(str(self.root / "scheduler.sqlite3"),
                                                                max_concurrent_jobs_per_user=2)
        load("cloud_calls").CloudCallStore(str(self.root / "scheduler.sqlite3"))
        self.agents = load("agent_tasks").AgentTaskStore(self.root / "agents.sqlite3")

    # workers
    def start_worker(self, port):
        log = open(self.root / f"worker-{port}.log", "a", encoding="utf-8")
        self.processes[port] = subprocess.Popen(
            [sys.executable, __file__, "worker", str(self.root), str(port), self.provider.base_url,
             str(self.stale_seconds)], stdout=log, stderr=subprocess.STDOUT, cwd=str(COMFY_ROOT))

    def start(self):
        for port in self.ports:
            self.start_worker(port)
        deadline = time.time() + 180
        while time.time() < deadline:
            with closing(sqlite3.connect(self.root / "scheduler.sqlite3")) as db:
                alive = db.execute("SELECT COUNT(*) FROM scheduler_workers").fetchone()[0]
            if alive >= len(self.ports):
                return
            time.sleep(1)
        raise RuntimeError("workers did not register")

    def kill(self, port):
        process = self.processes.pop(port)
        process.kill()
        process.wait(30)

    def stop(self):
        (self.root / "stop").write_text("1")
        for process in self.processes.values():
            try:
                process.wait(60)
            except subprocess.TimeoutExpired:
                process.kill()

    # workload
    def submit(self, prompt, outputs, owner, kind):
        self.sequence += 1
        prompt_id = f"{kind}-{self.sequence:05d}"
        self.scheduler.enqueue((0, prompt_id, prompt, {"client_id": "load"}, outputs, {}), owner, 8180)
        self.submitted[prompt_id] = (time.time(), owner, kind)
        return prompt_id

    def jobs(self, prompt_ids=None):
        with closing(sqlite3.connect(self.root / "scheduler.sqlite3")) as db:
            rows = db.execute("SELECT prompt_id, status, finished_at FROM scheduler_jobs").fetchall()
        result = {row[0]: (row[1], row[2]) for row in rows}
        return {p: result.get(p) for p in prompt_ids} if prompt_ids is not None else result

    def wait_finished(self, prompt_ids, timeout, on_tick=None):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.sample()
            if on_tick:
                on_tick()
            states = self.jobs(prompt_ids)
            if all(s and s[0] in ("completed", "failed", "cancelled", "worker_lost") for s in states.values()):
                return states
            time.sleep(1)
        return self.jobs(prompt_ids)

    def complete_agents(self):
        """Stand-in for the Agent service: finish every queued Agent task."""
        task = self.agents.claim()
        while task:
            self.agents.update(task["id"], task["lease"], state="completed",
                               result={"text": f"agent text lat=4 {task['id'][:6]}", "cost": "$0", "artifacts": []})
            self.agent_completions += 1
            task = self.agents.claim()

    def sample(self):
        try:
            import psutil
            available = psutil.virtual_memory().available
        except ImportError:
            available = None
        db_bytes = 0
        for name in ("scheduler.sqlite3", "scheduler.sqlite3-wal"):
            try:
                db_bytes += os.path.getsize(self.root / name)
            except FileNotFoundError:
                pass  # the WAL is removed at checkpoints
        in_flight = self.provider.in_flight()
        per_owner = {}
        for _, task in in_flight:
            owner = re.search(r"owner=(\S+)", task["text"])
            if owner:
                per_owner[owner.group(1)] = per_owner.get(owner.group(1), 0) + 1
        self.samples.append({"at": time.time(), "mem_available": available,
                             "disk_free": shutil.disk_usage(self.root).free, "db_bytes": db_bytes,
                             "provider_in_flight": len(in_flight), "processing": sum(1 for _, t in in_flight if t["started"])})

    # metrics
    def claims(self):
        events = []
        for port in self.ports:
            path = self.root / f"metrics-{port}.jsonl"
            if path.exists():
                events.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line)
        return events

    def report(self, prompt_ids, started_at):
        events = [e for e in self.claims() if e.get("kind") == "claim" and e["prompt_id"] in prompt_ids]
        locks = [e for e in self.claims() if e.get("kind") == "lock" and e["at"] >= started_at]
        first_claim = {}
        occupancy = {}
        for event in events:
            first_claim[event["prompt_id"]] = min(first_claim.get(event["prompt_id"], event["claimed"]), event["claimed"])
            occupancy[event["prompt_id"]] = occupancy.get(event["prompt_id"], 0) + event["released"] - event["claimed"]
        states = self.jobs(prompt_ids)
        waits = [first_claim[p] - self.submitted[p][0] for p in prompt_ids if p in first_claim]
        delivery = [states[p][1] - self.submitted[p][0] for p in prompt_ids
                    if states.get(p) and states[p][0] == "completed" and states[p][1]]
        samples = [s for s in self.samples if s["at"] >= started_at]

        def p95(values):
            return round(statistics.quantiles(values, n=20)[-1], 2) if len(values) >= 2 else (round(values[0], 2) if values else None)

        completed = sum(1 for s in states.values() if s and s[0] == "completed")
        return {
            "prompts": len(prompt_ids),
            "completed": completed,
            "success_rate": round(completed / len(prompt_ids), 4) if prompt_ids else None,
            "statuses": {status: sum(1 for s in states.values() if s and s[0] == status)
                         for status in {s[0] for s in states.values() if s}},
            "worker_seconds_total": round(sum(occupancy.values()), 1),
            "worker_seconds_per_prompt": round(sum(occupancy.values()) / max(1, len(occupancy)), 2),
            "claims_per_prompt": round(len(events) / max(1, len(prompt_ids)), 2),
            "queue_wait_p95_s": p95(waits),
            "delivery_p50_s": round(statistics.median(delivery), 1) if delivery else None,
            "delivery_p95_s": p95(delivery),
            "claim_latency_p95_s": p95([e["claim_latency"] for e in events]),
            "lock_errors": len(locks),
            "min_mem_available_gib": round(min(s["mem_available"] for s in samples) / 1024 ** 3, 2)
            if samples and samples[0]["mem_available"] else None,
            "min_disk_free_gib": round(min(s["disk_free"] for s in samples) / 1024 ** 3, 2) if samples else None,
            "db_growth_mib": round((samples[-1]["db_bytes"] - samples[0]["db_bytes"]) / 1024 ** 2, 2) if samples else None,
            "max_provider_in_flight": max((s["provider_in_flight"] for s in samples), default=0),
            "max_provider_processing": max((s["processing"] for s in samples), default=0),
        }

    def paid_posts_per_call(self):
        """POSTs received by the provider per logical call in the ledger."""
        with closing(sqlite3.connect(self.root / "scheduler.sqlite3")) as db:
            calls = db.execute("SELECT COUNT(*) FROM scheduler_cloud_calls").fetchone()[0]
            duplicate_positions = db.execute(
                "SELECT COUNT(*) FROM (SELECT prompt_id, node_id, list_index, operation_index, COUNT(*) AS n "
                "FROM scheduler_cloud_calls GROUP BY 1,2,3,4 HAVING n > 1)").fetchone()[0]
            task_ids = db.execute("SELECT COUNT(DISTINCT provider_task_id) FROM scheduler_cloud_calls "
                                  "WHERE provider_task_id IS NOT NULL").fetchone()[0]
        return {"ledger_calls": calls, "provider_posts": len(self.provider.posts),
                "distinct_task_ids_in_ledger": task_ids, "duplicate_call_positions": duplicate_positions,
                "max_posts_per_call": 1 if len(self.provider.posts) <= calls and not duplicate_positions else "VIOLATED"}


# -- scenarios ------------------------------------------------------------------------------

def owner(index):
    return f"{OWNER_PREFIX}{index:02d}"


def tagged(prompt, who):
    for node in prompt.values():
        text = node["inputs"].get("prompt")
        if isinstance(text, str):
            node["inputs"]["prompt"] = f"{text} owner={who}"
    return prompt


def scenario_light_task(run):
    """Eight prompts wait on the provider; a ninth light task must start before any returns."""
    started = time.time()
    waits = [run.submit(*tagged_pair(wan_prompt(40), owner(i)), owner(i), "wait8") for i in range(8)]
    time.sleep(3)
    light = run.submit(*light_prompt(1.0), owner(20), "light")
    states = run.wait_finished([light], 60)
    light_claim = min((e["claimed"] for e in run.claims() if e.get("prompt_id") == light), default=None)
    first_return = min((t["done"] for t in run.provider.tasks.values() if t["done"]), default=None)
    states_all = run.wait_finished(waits, 180)
    return {
        "light_status": states[light][0] if states.get(light) else None,
        "light_started_after_s": round(light_claim - started, 1) if light_claim else None,
        "first_provider_return_after_s": round(first_return - started, 1) if first_return else None,
        "light_started_before_first_return": bool(light_claim and (first_return is None or light_claim < first_return)),
        "metrics": run.report(waits + [light], started),
        "waiting_prompts_completed": sum(1 for s in states_all.values() if s and s[0] == "completed"),
    }


def tagged_pair(pair, who):
    prompt, outputs = pair
    return tagged(prompt, who), outputs


def scenario_level(run, level, cycles=3, latency=(12, 20)):
    """Keep ``level`` single-Wan prompts in flight for ``cycles`` rounds of submissions."""
    started = time.time()
    users = max(1, level // 2)
    submitted = []
    target = level * cycles
    active = set()
    while len(submitted) < target or active:
        states = run.jobs(list(active)) if active else {}
        for prompt_id, state in states.items():
            if state and state[0] in ("completed", "failed", "cancelled", "worker_lost"):
                active.discard(prompt_id)
        while len(active) < level and len(submitted) < target:
            who = owner(len(submitted) % users)
            prompt_id = run.submit(*tagged_pair(wan_prompt(random.uniform(*latency)), who), who, f"level{level}")
            submitted.append(prompt_id)
            active.add(prompt_id)
        run.sample()
        if time.time() - started > 900:
            break
        time.sleep(1)
    result = run.report(submitted, started)
    result["level"] = level
    result["users"] = users
    return result


def scenario_twenty_users(run):
    """20 users x 2 independent prompts, held at the provider until all 40 are in flight."""
    run.provider.hold.clear()
    started = time.time()
    prompts = []
    for index in range(20):
        for branch in range(2):
            who = owner(index)
            # Distinct text per branch: identical inputs would be answered from
            # ComfyUI's output cache on the same worker, without a provider call.
            prompts.append(run.submit(*tagged_pair(wan_prompt(1, f"u{index}b{branch}"), who), who, "users20"))
    deadline = time.time() + 300
    observed = {}
    reached_at = None
    while time.time() < deadline:
        run.sample()
        in_flight = run.provider.in_flight()
        observed = {}
        for _, task in in_flight:
            match = re.search(r"owner=(\S+)", task["text"])
            if match:
                observed[match.group(1)] = observed.get(match.group(1), 0) + 1
        if len(observed) >= 20 and all(count >= 2 for count in observed.values()):
            reached_at = time.time()
            break
        time.sleep(1)
    simultaneous = dict(observed)
    all_in_flight_at = time.time()
    run.provider.hold.set()  # concentrated return of all 40
    states = run.wait_finished(prompts, 600)
    drained_at = max((s[1] for s in states.values() if s and s[1]), default=None)
    result = run.report(prompts, started)
    result.update({
        "all_40_in_flight_after_s": round(reached_at - started, 1) if reached_at else None,
        "users_with_two_in_flight": sum(1 for c in simultaneous.values() if c >= 2),
        "simultaneous_in_flight": sum(simultaneous.values()),
        "concentrated_return_drain_s": round(drained_at - all_in_flight_at, 1) if drained_at else None,
        "provider_downloads": run.provider.downloads,
    })
    return result


def scenario_dual_reverse(run, count=4):
    """Two Wan branches in one prompt; the second finishes first. Order must follow the graph."""
    started = time.time()
    prompts = [run.submit(*tagged_pair(dual_prompt(14, 4), owner(30 + i)), owner(30 + i), "dual") for i in range(count)]
    states = run.wait_finished(prompts, 300)
    in_graph_order = reversed_at_provider = 0
    with closing(sqlite3.connect(run.root / "scheduler.sqlite3")) as db:
        for prompt_id in prompts:
            calls = dict(db.execute("SELECT node_id, provider_task_id FROM scheduler_cloud_calls WHERE prompt_id=?",
                                    (prompt_id,)).fetchall())
            expected = [calls.get("wan_a"), calls.get("wan_b")]
            order_file = run.root / "orders" / f"{prompt_id}.json"
            if order_file.exists() and json.loads(order_file.read_text()) == expected:
                in_graph_order += 1
            done_a = run.provider.tasks.get(expected[0], {}).get("done")
            done_b = run.provider.tasks.get(expected[1], {}).get("done")
            if done_a and done_b and done_b < done_a:
                reversed_at_provider += 1
    result = run.report(prompts, started)
    result["finished_in_reverse_at_provider"] = reversed_at_provider
    result["delivered_in_graph_order"] = in_graph_order
    return result


def scenario_agent_mixed(run, count=6):
    started = time.time()
    prompts = [run.submit(*tagged_pair(agent_wan_prompt(run.root, 6), owner(40 + i)), owner(40 + i), "agentwan")
               for i in range(count)]
    states = run.wait_finished(prompts, 300, on_tick=run.complete_agents)
    result = run.report(prompts, started)
    with closing(sqlite3.connect(run.root / "scheduler.sqlite3")) as db:
        rounds = [row[0] for row in db.execute(
            f"SELECT wait_round FROM scheduler_jobs WHERE prompt_id IN ({','.join('?' * len(prompts))})", prompts)]
    result["wait_rounds"] = rounds
    result["agent_tasks_completed"] = run.agent_completions
    return result


def scenario_faults(run):
    """Kill a worker mid-flight, hold a write lock, and run out of disk."""
    started = time.time()
    results = {}
    prompts = [run.submit(*tagged_pair(wan_prompt(8), owner(50 + i)), owner(50 + i), "fault") for i in range(8)]
    time.sleep(4)
    victim = run.ports[0]
    run.kill(victim)
    results["killed_port"] = victim

    holding = threading.Event()

    def hold_lock():
        while not holding.is_set():
            with closing(sqlite3.connect(run.root / "scheduler.sqlite3", timeout=30, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                time.sleep(1.5)
                db.execute("COMMIT")
            time.sleep(2)

    locker = threading.Thread(target=hold_lock, daemon=True)
    locker.start()
    time.sleep(run.stale_seconds + 4)
    run.start_worker(victim)
    states = run.wait_finished(prompts, 300)
    holding.set()
    results["after_kill_and_lock"] = run.report(prompts, started)

    (run.root / "control.json").write_text(json.dumps({"hide_free_bytes": shutil.disk_usage(run.root).free}))
    blocked_at = time.time()
    disk_prompts = [run.submit(*tagged_pair(wan_prompt(3), owner(60 + i)), owner(60 + i), "diskfull") for i in range(3)]
    posts_before = len(run.provider.posts)
    time.sleep(15)
    results["posts_while_disk_full"] = len(run.provider.posts) - posts_before
    (run.root / "control.json").write_text(json.dumps({"hide_free_bytes": 0}))
    states = run.wait_finished(disk_prompts, 300)
    results["disk_full"] = run.report(disk_prompts, blocked_at)
    return results


def _seedance_reference(pair):
    """Seedance 2.5 Omni needs one reference; an image tensor stands in."""
    prompt, outputs = pair
    prompt["source"] = {"class_type": "LoadSource", "inputs": {}}
    for node in prompt.values():
        if node["class_type"] == "ComfyUI-Seedance 2.5 Omni-to-Video":
            for key in ("video_01", "image_01", "asset_01"):
                node["inputs"].pop(key, None)
            node["inputs"]["image_01"] = ["source", 0]
    return prompt, outputs


def scenario_seedance_light(run):
    """Eight Seedance prompts wait at Ark; a ninth light task must start before any returns."""
    started = time.time()
    waits = [run.submit(*tagged_pair(sd(seedance_prompt(40, f"w{i}")), owner(i)), owner(i), "sdwait8")
             for i in range(8)]
    time.sleep(3)
    light = run.submit(*light_prompt(1.0), owner(20), "sdlight")
    run.wait_finished([light], 60)
    light_claim = min((e["claimed"] for e in run.claims() if e.get("prompt_id") == light), default=None)
    states_all = run.wait_finished(waits, 240)
    first_return = min((t["done"] for t in run.provider.tasks.values() if t["done"] and t.get("provider") == "ark"
                        and t["accepted"] >= started), default=None)
    return {
        "light_started_after_s": round(light_claim - started, 1) if light_claim else None,
        "first_ark_return_after_s": round(first_return - started, 1) if first_return else None,
        "light_started_before_first_return": bool(light_claim and (first_return is None or light_claim < first_return)),
        "waiting_prompts_completed": sum(1 for s in states_all.values() if s and s[0] == "completed"),
        "metrics": run.report(waits + [light], started),
    }


def scenario_mixed_providers(run, count=8):
    """Seedance and Wan at once; Seedance is slow, Wan must keep returning."""
    started = time.time()
    slow = [run.submit(*tagged_pair(sd(seedance_prompt(45, f"slow{i}")), owner(80 + i)), owner(80 + i), "mixsd")
            for i in range(count)]
    fast = [run.submit(*tagged_pair(wan_prompt(5, f"fast{i}"), owner(90 + i)), owner(90 + i), "mixwan")
            for i in range(count)]
    fast_states = run.wait_finished(fast, 120)
    fast_done = max((s[1] for s in fast_states.values() if s and s[1]), default=None)
    seedance_running = sum(1 for _, task in run.provider.in_flight() if task.get("provider") == "ark")
    slow_states = run.wait_finished(slow, 300)
    with closing(sqlite3.connect(run.root / "scheduler.sqlite3")) as db:
        wrong = db.execute(
            "SELECT COUNT(*) FROM scheduler_cloud_calls WHERE (provider='seedance_ark' AND provider_task_id NOT LIKE 'cgt-%') "
            "OR (provider<>'seedance_ark' AND provider_task_id LIKE 'cgt-%')").fetchone()[0]
    return {
        "wan_completed": sum(1 for s in fast_states.values() if s and s[0] == "completed"),
        "wan_all_done_after_s": round(fast_done - started, 1) if fast_done else None,
        "seedance_still_running_when_wan_done": seedance_running,
        "seedance_completed": sum(1 for s in slow_states.values() if s and s[0] == "completed"),
        "calls_with_wrong_provider_task_id": wrong,
        "metrics": run.report(slow + fast, started),
    }


def scenario_seedance_twenty_users(run):
    """20 users each run one two-segment Seedance prompt: 40 Ark tasks held, then released."""
    run.provider.hold.clear()
    started = time.time()
    prompts = []
    for index in range(20):
        who = owner(index)
        # Segment labels differ ("segment a"/"segment b") and the owner tag
        # differs per user, so the output cache never answers for another call.
        prompts.append(run.submit(*tagged_pair(sd(seedance_dual_prompt(1, 1)), who), who, "sd20"))
    deadline = time.time() + 300
    reached_at = None
    observed = {}
    while time.time() < deadline:
        run.sample()
        observed = {}
        for _, task in run.provider.in_flight():
            match = re.search(r"owner=(\S+)", task["text"])
            if match and task.get("provider") == "ark":
                observed[match.group(1)] = observed.get(match.group(1), 0) + 1
        if len(observed) >= 20 and all(count >= 2 for count in observed.values()):
            reached_at = time.time()
            break
        time.sleep(1)
    released_at = time.time()
    run.provider.hold.set()
    states = run.wait_finished(prompts, 600)
    drained_at = max((s[1] for s in states.values() if s and s[1]), default=None)
    in_order = 0
    with closing(sqlite3.connect(run.root / "scheduler.sqlite3")) as db:
        for prompt_id in prompts:
            calls = dict(db.execute("SELECT node_id, provider_task_id FROM scheduler_cloud_calls WHERE prompt_id=?",
                                    (prompt_id,)).fetchall())
            order_file = run.root / "orders" / f"{prompt_id}.json"
            if order_file.exists() and json.loads(order_file.read_text()) == [calls.get("sd_a"), calls.get("sd_b")]:
                in_order += 1
    result = run.report(prompts, started)
    result.update({
        "all_40_in_flight_after_s": round(reached_at - started, 1) if reached_at else None,
        "users_with_two_in_flight": sum(1 for c in observed.values() if c >= 2),
        "simultaneous_in_flight": sum(observed.values()),
        "concentrated_return_drain_s": round(drained_at - released_at, 1) if drained_at else None,
        "delivered_in_graph_order": in_order,
    })
    return result


sd = _seedance_reference

SCENARIOS = ("light", "levels", "users20", "dual", "agent", "faults", "gc", "seedance", "mixed", "sd20")


def scenario_checkpoint_gc(run, rounds=3, per_round=12):
    """Three rounds of fixed mixed load, each followed by a collection sweep (P1-D).

    Each round has successful single and dual Wan prompts, Agent + Wan prompts
    (cross-worker resume), a provider-side failure and a cancelled prompt.
    A long-running prompt from another user stays active through every sweep.
    """
    import importlib.util as util

    def load(name):
        spec = util.spec_from_file_location(f"gc_{name}", AM_ROOT / "utils" / f"{name}.py")
        module = util.module_from_spec(spec)
        sys.modules[f"gc_{name}"] = module
        spec.loader.exec_module(module)
        return module

    storage = load("checkpoint_storage").CheckpointStorage(
        run.scheduler, run.root / "checkpoints", run.agents.path, str(run.root / "history.sqlite3"), run.root / "output")
    import hashlib

    def directory(prompt_id):
        return run.root / "checkpoints" / hashlib.sha256(prompt_id.encode()).hexdigest()

    active = run.submit(*tagged_pair(wan_prompt(600), owner(70)), owner(70), "gc-active")
    report = {"rounds": []}
    all_prompts = []
    for number in range(rounds):
        started = time.time()
        prompts = []
        for index in range(per_round):
            who = owner(71 + index % 6)
            if index % 4 == 0:
                pair = dual_prompt(6, 3)
            elif index % 4 == 1:
                pair = agent_wan_prompt(run.root, 4)
            else:
                pair = wan_prompt(5)
            prompts.append(run.submit(*tagged_pair(pair, who), who, f"gc{number}"))
        failing, _ = wan_prompt(3, "fail=1")
        prompts.append(run.submit(*tagged_pair((failing, ["preview"]), owner(77)), owner(77), f"gc{number}-fail"))
        cancelled = run.submit(*tagged_pair(wan_prompt(3), owner(78)), owner(78), f"gc{number}-cancel")
        run.scheduler.cancel(cancelled, admin=True)
        prompts.append(cancelled)
        states = run.wait_finished(prompts, 600, on_tick=run.complete_agents)
        before = {p: directory(p).exists() for p in prompts + [active]}
        sizes = sum(f.stat().st_size for f in (run.root / "checkpoints").rglob("*") if f.is_file())
        sweep = storage.sweep()
        reasons = {}
        for row in sweep:
            reasons[row["reason"]] = reasons.get(row["reason"], 0) + 1
        after = {p: directory(p).exists() for p in prompts + [active]}
        completed = [p for p in prompts if states[p] and states[p][0] == "completed"]
        failed = [p for p in prompts if states[p] and states[p][0] == "failed"]
        histories_ok = 0
        with closing(sqlite3.connect(run.root / "history.sqlite3")) as db:
            for prompt_id in completed:
                data = db.execute("SELECT data FROM history WHERE prompt_id=?", (prompt_id,)).fetchone()
                files = re.findall(r'"filename":\s*"([^"]+\.mp4)",\s*"subfolder":\s*"([^"]*)"', data[0] if data else "")
                if files and all((run.root / "output" / sub / name).is_file() for name, sub in files):
                    histories_ok += 1
        report["rounds"].append({
            "round": number + 1,
            "statuses": {status: sum(1 for s in states.values() if s and s[0] == status)
                         for status in {s[0] for s in states.values() if s}},
            "checkpoint_bytes_before_sweep": sizes,
            "reclaimed_bytes": sum(row.get("reclaimed", 0) for row in sweep),
            "sweep_reasons": reasons,
            "completed_dirs_left": sum(1 for p in completed if after[p]),
            "failed_dirs_kept_24h": sum(1 for p in failed if after[p]),
            "active_prompt_dir_kept": after[active] if before[active] else "no checkpoint yet",
            "completed_histories_with_files": f"{histories_ok}/{len(completed)}",
            "seconds": round(time.time() - started, 1),
        })
        all_prompts += prompts
    # Age the failed prompts past the 24 h retention, then sweep again.
    with closing(sqlite3.connect(run.root / "scheduler.sqlite3")) as db:
        db.execute("UPDATE scheduler_jobs SET finished_at = finished_at - 90000 WHERE status='failed'")
        db.commit()
    storage.sweep()
    report["failed_dirs_after_retention"] = sum(
        1 for p in all_prompts if run.jobs([p])[p][0] == "failed" and directory(p).exists())
    report["active_prompt_status"] = run.jobs([active])[active][0]
    report["active_prompt_dir_after_all_sweeps"] = directory(active).exists()
    run.scheduler.cancel(active, admin=True)
    return report


def run_all(out, workers=8, levels=(6, 16, 24, 32, 40), root=None, only=SCENARIOS):
    import av
    import io
    import numpy as np

    buffer = io.BytesIO()
    with av.open(buffer, mode="w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=8)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        for index in range(8):
            frame = av.VideoFrame.from_ndarray(np.full((48, 64, 3), index * 30, dtype=np.uint8), format="rgb24")
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode():
            container.mux(packet)
    provider = SimProvider(video=buffer.getvalue()).start()
    root = Path(root or tempfile.mkdtemp(prefix="am-load-"))
    run = Run(root, workers, provider)
    report = {"root": str(root), "workers": workers, "provider": "simulated OPC (local HTTP)", "started_at": time.time()}
    try:
        run.start()
        report["startup_s"] = round(time.time() - report["started_at"], 1)
        steps = {
            "light": ("light_task", lambda: scenario_light_task(run)),
            "levels": ("levels", lambda: [scenario_level(run, level) for level in levels]),
            "users20": ("twenty_users", lambda: scenario_twenty_users(run)),
            "dual": ("dual_reverse", lambda: scenario_dual_reverse(run)),
            "agent": ("agent_mixed", lambda: scenario_agent_mixed(run)),
            "faults": ("faults", lambda: scenario_faults(run)),
            "gc": ("checkpoint_gc", lambda: scenario_checkpoint_gc(run)),
            "seedance": ("seedance_light", lambda: scenario_seedance_light(run)),
            "mixed": ("mixed_providers", lambda: scenario_mixed_providers(run)),
            "sd20": ("seedance_twenty_users", lambda: [scenario_seedance_twenty_users(run) for _ in range(3)]),
        }
        for name in only:
            key, step = steps[name]
            print(f"scenario {name} ...", flush=True)
            report[key] = step()
            print(json.dumps(report[key], ensure_ascii=False, default=str)[:600], flush=True)
        report["paid_calls"] = run.paid_posts_per_call()
        report["provider"] = {"posts": len(provider.posts), "downloads": provider.downloads,
                              "ark_posts": sum(1 for t in provider.tasks.values() if t.get("provider") == "ark"),
                              "max_accepted": provider.max_accepted, "max_processing": provider.max_processing}
    finally:
        run.stop()
        provider.stop()
        report["finished_at"] = time.time()
        Path(out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run")
    run.add_argument("--out", required=True)
    run.add_argument("--workers", type=int, default=8)
    run.add_argument("--levels", default="6,16,24,32,40")
    run.add_argument("--root")
    run.add_argument("--only", default=",".join(SCENARIOS))
    worker = sub.add_parser("worker")
    worker.add_argument("root")
    worker.add_argument("port", type=int)
    worker.add_argument("provider_url")
    worker.add_argument("stale_seconds", type=int)
    args = parser.parse_args()
    if args.command == "worker":
        worker_main(args.root, args.port, args.provider_url, args.stale_seconds)
    else:
        run_all(args.out, args.workers, tuple(int(x) for x in args.levels.split(",")), args.root,
                tuple(args.only.split(",")))


if __name__ == "__main__":
    main()
