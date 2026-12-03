"""A real, paid run of submit -> poll -> collect against the live OPC provider.

Unlike wan_async_smoke.py (fake provider, no cost), this uses the production
config and the reference images a real workflow used, so it exercises the
signed upload, the provider's queueing and the polling contract for real.

Run on the server:
    python3 tests/manual/wan_async_live.py [--duration 5]
"""

import json
import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
WAN_ROOT = "/mnt/ComfyUI"
REAL_PLUGIN = os.path.join(WAN_ROOT, "custom_nodes", "ComfyUI-Wan3.0-API")
FIXTURE = os.path.join(REPO, "tests", "fixtures", "real_wan_reference_prompt.json")
INPUT_DIR = os.path.join(WAN_ROOT, "input")

sys.path.insert(0, os.path.join(REPO, "utils"))
sys.path.insert(0, WAN_ROOT)

import cloud_calls  # noqa: E402
import wan_adapter  # noqa: E402


def resolve_images(prompt):
    wanted = [
        os.path.basename(str(node["inputs"]["image"]))
        for node in prompt.values()
        if node.get("class_type") == "LoadImage"
    ]
    index = {}
    for root_dir, _, filenames in os.walk(INPUT_DIR):
        for name in filenames:
            index.setdefault(name, os.path.join(root_dir, name))
    return [(name, index[name]) for name in wanted if name in index]


def main():
    duration = 5
    for index, arg in enumerate(sys.argv[1:]):
        if arg == "--duration":
            duration = int(sys.argv[index + 2])

    data = json.load(open(FIXTURE, encoding="utf-8"))
    prompt = data["prompt"]
    node = next(v for v in prompt.values()
                if v.get("class_type") == "Wan 3.0 API Reference To Video")
    images = resolve_images(prompt)
    print("provider              :", end=" ")
    adapter = wan_adapter.WanAdapter(
        cloud_calls.CloudCallStore("/tmp/wan-live-ledger.sqlite3"),
        plugin_dir=REAL_PLUGIN,
    )
    print(adapter.provider())
    print("reference images      :", len(images))

    module = adapter._package
    media_module = module.module("media")
    from PIL import Image
    import numpy as np
    import torch

    media = []
    for name, path in images:
        array = np.array(Image.open(path).convert("RGB")).astype("float32") / 255.0
        blob = media_module.first_image_blob(torch.from_numpy(array))
        media.append((blob, "Image", "Reference"))
        print("   ", name, blob.content_type, len(blob.data) // 1024, "KB")

    inputs = node["inputs"]
    models = module.models
    request = models.WanVideoRequest(
        model_version=inputs["model_version"],
        prompt="真实链路验证：一位模特身穿外套自然站立，镜头缓慢推进，柔和自然光。",
        resolution="480P",
        aspect_ratio=inputs["aspect_ratio"],
        duration=duration,
        session_id="wan3-live-%d" % int(time.time()),
        negative_prompt="",
        enhance_prompt=inputs["enhance_prompt"],
        seed=None,
        super_resolution="Disabled",
        audio_generation="Disabled",
    )

    started = time.time()
    print("\n--- submit (paid) ---")
    call = adapter.submit(
        prompt_id="live-%d" % int(time.time()),
        owner_id="live-test",
        node_id="17",
        list_index=0,
        operation_index=0,
        request=request,
        media=media,
        prompt_required=False,
    )
    submitted = time.time() - started
    print("state                 :", call["state"])
    print("provider_task_id      :", call["provider_task_id"])
    print("submit wall time      : %.1fs  <- a worker would have been held only this long" % submitted)
    if call["state"] != "polling":
        print("submission did not reach polling; stopping")
        return 1

    print("\n--- poll (no worker held) ---")
    deadline = time.time() + 1800
    polls = 0
    while time.time() < deadline:
        row = adapter.poll(call["call_id"])
        polls += 1
        state = row["state"]
        print("  poll %-3d state=%-10s provider=%s" % (polls, state, row["provider_state"] or "-"))
        if state == "succeeded":
            break
        if state == "failed":
            print("FAILED:", row["error"])
            return 1
        time.sleep(5)

    if row["state"] != "succeeded":
        print("timed out waiting for the provider")
        return 1

    refs = json.loads(row["result_refs"] or "{}")
    elapsed = time.time() - started
    print("\n--- result ---")
    print("video_url             :", refs.get("video_url"))
    print("task_id               :", refs.get("task_id"))
    print("total time            : %.0fs" % elapsed)
    print("worker held for       : %.1fs (%.1f%% of the task)"
          % (submitted, submitted / elapsed * 100))
    print("poll count            :", polls)

    keys = json.loads(row["input_refs"]).get("oss_keys") or []
    removed = adapter.cleanup_media(keys)
    print("oss objects removed   :", removed, "/", len(keys))
    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
