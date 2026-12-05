"""Real Ark run of the two-segment Seedance shape, through the async hook. BILLED.

Runs on a workstation, not a production server: real executor, real Seedance
plugin and its real config.local.json key, Account Manager hook, ledger,
poller and resume, all on a temporary database and output folder.

    python tests/manual/seedance_real_e2e.py --out report.json [--resolution 480p] [--duration 4]

Graph: synthetic reference image -> two Seedance 2.5 Omni calls (segment 1 / 2)
-> two Preview Video downloads -> Concat Video Files. The Agent and asset
creation nodes of the production graph are left out, so the run creates no
Ark assets and calls no Agent service; the two segment prompts are fixed.

Round 1 submits both segments and releases the "instance"; the real poller
checks Ark until both finish; round 2 runs as a different port and must
deliver from the ledger without a new POST. The report counts every POST and
records token usage and the estimated cost. Signed URLs are not written out.
"""

import argparse
import copy
import importlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path
from urllib.parse import urlsplit

TESTS = Path(__file__).resolve().parents[1]
AM_ROOT = TESTS.parent
COMFY_ROOT = AM_ROOT.parents[1]
SEEDANCE_DIR = Path(os.environ.get("ACCOUNT_MANAGER_SEEDANCE_PLUGIN_DIR") or AM_ROOT.parent / "ComfyUI-Seedance")
sys.path.insert(0, str(COMFY_ROOT))

MAX_ESTIMATED_CNY = 20.0
SEGMENTS = (
    "SEG-ONE 竖屏商品短片第一段：一只红色陶瓷马克杯放在木桌上，镜头缓慢推近，热气升起，暖色晨光。",
    "SEG-TWO 竖屏商品短片第二段：同一只红色马克杯，镜头环绕半圈，桌面有咖啡豆，画面收尾定格在杯身。",
)


def reference_image(path):
    """A synthetic product picture: no real person, no third-party content."""
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (720, 1280), (236, 222, 200))
    draw = ImageDraw.Draw(image)
    for y in range(1280):
        shade = int(236 - y * 0.05)
        draw.line([(0, y), (720, y)], fill=(shade, shade - 12, shade - 34))
    draw.rectangle([0, 820, 720, 1280], fill=(140, 96, 60))
    draw.rounded_rectangle([250, 560, 470, 860], radius=26, fill=(200, 36, 40))
    draw.ellipse([250, 530, 470, 600], fill=(170, 26, 30))
    draw.arc([430, 620, 540, 780], start=270, end=90, fill=(200, 36, 40), width=26)
    image.save(path)
    return path


def redact(url):
    parts = urlsplit(str(url or ""))
    return f"{parts.scheme}://{parts.netloc}{parts.path}" + ("?<signed>" if parts.query else "")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--resolution", default="480p")
    parser.add_argument("--duration", default="4")
    parser.add_argument("--ratio", default="9:16")
    parser.add_argument("--timeout", type=int, default=1800)
    options = parser.parse_args()

    from comfy.cli_args import args
    args.cpu = True
    import av
    import execution
    import folder_paths
    import nodes as core_nodes
    import numpy as np
    import torch
    from comfy_execution import checkpoint as checkpoint_api

    def package(name, path):
        module = types.ModuleType(name)
        module.__path__ = [str(path)]
        sys.modules[name] = module

    package("real_am", AM_ROOT / "utils")
    package("real_llm", COMFY_ROOT / "custom_nodes" / "ComfyUI-LLM")
    imp = importlib.import_module
    Scheduler = imp("real_am.scheduler_store").SchedulerStore
    AgentStore = imp("real_am.agent_tasks").AgentTaskStore
    AgentRoutes = imp("real_am.agent_task_routes").AgentTaskRoutes
    wan_workflow = imp("real_am.wan_workflow")
    seedance_workflow = imp("real_am.seedance_workflow")
    seedance_adapter = imp("real_am.seedance_adapter")
    CloudCallStore = imp("real_am.cloud_calls").CloudCallStore
    CloudPoller = imp("real_am.cloud_poller").CloudPoller
    Storage = imp("real_am.checkpoint_storage").CheckpointStorage
    Registry = imp("real_am.checkpoint_registry").CheckpointRegistry
    llm = imp("real_llm.nodes")

    spec = importlib.util.spec_from_file_location(
        "seedance_real", SEEDANCE_DIR / "py" / "__init__.py",
        submodule_search_locations=[str(SEEDANCE_DIR / "py")])
    seedance_package = importlib.util.module_from_spec(spec)
    sys.modules["seedance_real"] = seedance_package
    spec.loader.exec_module(seedance_package)
    seedance_nodes = sys.modules["seedance_real.nodes"]

    root = Path(tempfile.mkdtemp(prefix="seedance-real-"))
    output = root / "output"
    output.mkdir()
    image_path = reference_image(root / "reference.png")
    database = str(root / "scheduler.sqlite3")
    scheduler = Scheduler(database, max_concurrent_jobs_per_user=4)
    agents = AgentStore(root / "agents.sqlite3")
    sessions = types.SimpleNamespace(_local_owner=lambda prompt_id: "real-test",
                                     users_db=types.SimpleNamespace(get_user=lambda **kw: ("real-test", {})))

    class Server:
        client_id = "real"
        last_node_id = None

        def __init__(self):
            self.events = []

        def send_sync(self, event, data, sid=None):
            self.events.append(event)

    server = Server()
    routes = AgentRoutes(agents, sessions, None, scheduler, server)
    checkpoints = root / "checkpoints"
    storage = Storage(scheduler, checkpoints, agents.path, str(root / "history.sqlite3"), output)
    scheduler.disk_budget = storage
    registry = Registry(database)
    ledger = CloudCallStore(database)
    adapter = seedance_adapter.SeedanceAdapter(ledger, plugin_dir=str(SEEDANCE_DIR), lease_owner="real-poller")

    posts = []
    video_api = adapter._package.video
    real_submit = video_api.submit_video_generation

    def counted_submit(client, model, payload, provider="ark"):
        posts.append(time.time())
        return real_submit(client, model, payload, provider=provider)

    video_api.submit_video_generation = counted_submit
    queries = []
    real_fetch = video_api.fetch_video_status

    def counted_fetch(client, task_id):
        info = real_fetch(client, task_id)
        queries.append((time.time(), task_id, str((info or {}).get("status"))))
        return info

    video_api.fetch_video_status = counted_fetch

    workflow = seedance_workflow.SeedanceWorkflow(routes, checkpoints, ledger=ledger, adapter=adapter,
                                                  registry=registry)
    dispatcher = wan_workflow.WorkflowDispatcher([workflow], resume_interval=0)
    poller = CloudPoller(ledger, adapter, providers=seedance_adapter.PROVIDERS)
    checkpoint_api._factory = dispatcher.checkpoint
    seedance_nodes._workflow_hook = lambda: workflow
    folder_paths.get_output_directory = lambda: str(output)

    class Reference:
        RETURN_TYPES = ("IMAGE",)
        FUNCTION = "run"

        @classmethod
        def INPUT_TYPES(cls):
            return {"required": {}}

        def run(self):
            from PIL import Image
            data = np.asarray(Image.open(image_path).convert("RGB"), dtype=np.float32) / 255.0
            return (torch.from_numpy(data)[None],)

    core_nodes.NODE_CLASS_MAPPINGS.update(seedance_package.NODE_CLASS_MAPPINGS)
    core_nodes.NODE_CLASS_MAPPINGS["ComfyUI-LLM Concat Video Files"] = llm.NODE_CLASS_MAPPINGS[
        "ComfyUI-LLM Concat Video Files"]
    core_nodes.NODE_CLASS_MAPPINGS["RealReference"] = Reference

    model = "doubao-seedance-2-5-260628"

    def omni(text):
        return {"class_type": "ComfyUI-Seedance 2.5 Omni-to-Video", "inputs": {
            "model": model, "omni_reference_task_type": "auto", "prompt": text,
            "resolution": options.resolution, "duration": options.duration, "ratio": options.ratio,
            "generate_audio": "开启", "watermark": False, "image_01": ["ref", 0]}}

    prompt = {
        "ref": {"class_type": "RealReference", "inputs": {}},
        "29": omni(SEGMENTS[0]),
        "33": omni(SEGMENTS[1]),
        "30": {"class_type": "ComfyUI-Seedance Preview Video", "inputs": {"video_url": ["29", 0]}},
        "34": {"class_type": "ComfyUI-Seedance Preview Video", "inputs": {"video_url": ["33", 0]}},
        "35": {"class_type": "ComfyUI-LLM Concat Video Files", "inputs": {
            "video_1": ["30", 0], "video_2": ["34", 0], "filename_prefix": "video/RealSeedance"}},
    }

    # Upper bound before paying: Ark bills output tokens ~ width*height*fps*seconds/1024.
    sizes = {"480p": (480, 864), "720p": (720, 1280), "1080p": (1080, 1920)}
    width, height = sizes[options.resolution]
    estimate_tokens = width * height * 24 * int(options.duration) / 1024
    estimate_cny = 2 * estimate_tokens * 70 / 1_000_000
    if estimate_cny > MAX_ESTIMATED_CNY:
        raise SystemExit(f"estimated ¥{estimate_cny:.2f} exceeds the ¥{MAX_ESTIMATED_CNY} cap")

    report = {"root": str(root), "params": {"model": model, "resolution": options.resolution,
                                            "duration": options.duration, "ratio": options.ratio},
              "estimate_cny_before": round(estimate_cny, 2), "rounds": []}

    def run_round(port):
        item = scheduler.claim(port, port)
        if item is None:
            raise RuntimeError("nothing to claim")
        executor = execution.PromptExecutor(server, cache_type=execution.CacheType.CLASSIC,
                                            cache_args={"ram": 0, "ram_inactive": 0})
        started = time.time()
        executor.execute(copy.deepcopy(item[2]), item[1], item[3], item[4])
        waiting = any(event == "execution_waiting" for event, _ in executor.status_messages)
        if executor.success and waiting:
            dispatcher.suspend(item[1], port)
        else:
            scheduler.complete(item[1], port, executor.success)
        errors = [data for event, data in executor.status_messages if event == "execution_error"]
        report["rounds"].append({"port": port, "seconds_on_worker": round(time.time() - started, 1),
                                 "success": executor.success, "waiting": waiting, "posts_so_far": len(posts),
                                 "error": errors[0]["exception_message"] if errors else None})
        return executor, waiting

    started = time.time()
    try:
        scheduler.enqueue((0, "real-parent", prompt, {"client_id": "real"}, ["30", "34", "35"], {}),
                          "real-test", 8180)
        first, waiting = run_round(8180)
        if not (first.success and waiting):
            raise RuntimeError(f"round 1 did not hand off: {report['rounds'][-1]}")
        report["accepted_after_s"] = round(time.time() - started, 1)

        deadline = time.time() + options.timeout
        resumed = 0
        while time.time() < deadline and not resumed:
            poller.run_once()
            resumed = dispatcher.resume_ready()
            if not resumed:
                time.sleep(10)
        report["provider_finished_after_s"] = round(time.time() - started, 1)
        calls = ledger.by_prompt("real-parent")
        report["calls"] = [{
            "node": call["node_id"], "state": call["state"], "task_id": call["provider_task_id"],
            "provider_state": call["provider_state"], "polls": call["poll_attempts"],
            "error": call["error"],
        } for call in calls]
        if not resumed:
            raise RuntimeError("timed out waiting for Ark")

        final, waiting = run_round(8181)
        report["delivered_after_s"] = round(time.time() - started, 1)
        report["job_status"] = scheduler.get_job("real-parent")["status"]
        tokens = 0
        for call in ledger.by_prompt("real-parent"):
            refs = json.loads(call["result_refs"] or "{}")
            info = refs.get("task_info") or {}
            usage = (info.get("usage") or {}).get("total_tokens") or 0
            tokens += int(usage)
            for row in report["calls"]:
                if row["node"] == call["node_id"]:
                    row.update(tokens=usage, video_url=redact(refs.get("video_url")),
                               resolution=info.get("resolution"), duration=info.get("duration"),
                               ratio=info.get("ratio"), seed=info.get("seed"))
        report["total_tokens"] = tokens
        report["estimated_cost_cny"] = round(tokens * 70 / 1_000_000, 4)
        if final.success:
            images = final.history_result["outputs"]["35"]["images"]
            path = output / images[0]["subfolder"] / images[0]["filename"]
            with av.open(str(path)) as container:
                video = container.streams.video[0]
                report["final_video"] = {
                    "bytes": path.stat().st_size, "duration_s": round(float(container.duration or 0) / 1e6, 2),
                    "size": [video.width, video.height], "audio_streams": len(container.streams.audio),
                }
            report["segment_files"] = sorted(str(p.relative_to(output)) for p in output.rglob("*.mp4"))
        report["paid_posts"] = len(posts)
        report["status_queries"] = len(queries)
        report["query_statuses_seen"] = sorted({status for _, _, status in queries})
        report["leftover_part_files"] = len(list(output.rglob("*.part")))
    finally:
        report["finished_after_s"] = round(time.time() - started, 1)
        Path(options.out).write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
