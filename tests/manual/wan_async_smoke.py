"""End-to-end run of the async Wan path against the real plugin and a fake provider.

Uses the plugin's own client, config and OSS code, and a real prompt lifted from
scheduler.sqlite3, with the provider pointed at a local server so nothing is
paid for. Run on the server:

    python3 tests/manual/wan_async_smoke.py
"""

import json
import os
import shutil
import ssl
import sys
import tempfile
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REAL_PLUGIN = "/mnt/ComfyUI/custom_nodes/ComfyUI-Wan3.0-API"
FIXTURE = os.path.join(REPO, "tests", "fixtures", "real_wan_reference_prompt.json")
INPUT_DIR = "/mnt/ComfyUI/input"
PORT = 8899

STATE = {"mode": "running", "created": 0, "queries": 0}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        STATE["created"] += 1
        STATE["last_payload"] = body
        self._json({"data": {"task_id": "fake-task-001", "task_status": "QUEUED"}})

    def do_GET(self):
        STATE["queries"] += 1
        status = "RUNNING" if STATE["mode"] == "running" else "SUCCEEDED"
        output = {} if status == "RUNNING" else {
            "video_url": "https://127.0.0.1:%d/v.mp4" % PORT
        }
        self._json({"data": {"task_id": "fake-task-001", "task_status": status, "output": output}})


def make_cert(directory):
    """Self-signed cert: the plugin refuses anything that is not an HTTPS origin."""
    cert = os.path.join(directory, "cert.pem")
    key = os.path.join(directory, "key.pem")
    os.system(
        "openssl req -x509 -newkey rsa:2048 -keyout %s -out %s -days 1 -nodes "
        "-subj /CN=127.0.0.1 -addext subjectAltName=IP:127.0.0.1 >/dev/null 2>&1"
        % (key, cert)
    )
    if not (os.path.isfile(cert) and os.path.isfile(key)):
        raise SystemExit("FAIL: could not create a test certificate")
    return cert, key


def trust_only_this_run():
    """Accept the throwaway certificate without weakening anything else."""
    import requests

    original = requests.Session.request

    def patched(self, *args, **kwargs):
        kwargs["verify"] = False
        return original(self, *args, **kwargs)

    requests.Session.request = patched
    try:
        import urllib3

        urllib3.disable_warnings()
    except Exception:
        pass


def make_plugin_copy(root, base_url):
    target = os.path.join(root, "ComfyUI-Wan3.0-API-Test")
    shutil.copytree(REAL_PLUGIN, target, ignore=shutil.ignore_patterns("__pycache__", "*.log"))
    config_path = os.path.join(target, "config.local.json")
    config = json.load(open(config_path, encoding="utf-8"))
    config["opc_base_url"] = base_url
    config["opc_api_key"] = "test-key"
    config["opc_poll_interval"] = 1
    config["opc_max_wait_seconds"] = 60
    json.dump(config, open(config_path, "w", encoding="utf-8"), indent=2)
    return target


def resolve_images(prompt):
    """Walk the fixture's image links down to the files that really exist.

    ComfyUI input names live in per-user subdirectories, so the lookup has to
    search the whole tree rather than the top level.
    """
    wanted = []
    for node in prompt.values():
        if node.get("class_type") == "LoadImage":
            wanted.append(os.path.basename(str(node["inputs"]["image"])))
    index = {}
    for root_dir, _, filenames in os.walk(INPUT_DIR):
        for name in filenames:
            index.setdefault(name, os.path.join(root_dir, name))
    return [index[name] for name in wanted if name in index]


def main():
    sys.path.insert(0, os.path.join(REPO, "utils"))
    # The plugin imports folder_paths, which only resolves inside ComfyUI.
    sys.path.insert(0, os.path.dirname(os.path.dirname(REAL_PLUGIN)))
    import cloud_calls
    import wan_adapter

    prompt = json.load(open(FIXTURE, encoding="utf-8"))["prompt"]
    wan_node = next(v for v in prompt.values()
                    if v.get("class_type") == "Wan 3.0 API Reference To Video")
    images = resolve_images(prompt)
    print("real prompt nodes      :", len(prompt))
    print("real reference images  :", len(images), [os.path.basename(p) for p in images])
    if len(images) < 2:
        raise SystemExit("FAIL: cannot find the reference images this prompt needs")

    workdir = tempfile.mkdtemp(prefix="wan-async-")
    cert, key = make_cert(workdir)
    base_url = "https://127.0.0.1:%d" % PORT
    plugin_dir = make_plugin_copy(workdir, base_url)
    trust_only_this_run()
    ledger = cloud_calls.CloudCallStore(os.path.join(workdir, "cloud.sqlite3"))
    adapter = wan_adapter.WanAdapter(ledger, plugin_dir=plugin_dir)

    server = HTTPServer(("127.0.0.1", PORT), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        module = adapter._package
        media_module = module.module("media")
        files_module = module.module("image_files")
        blob_of = media_module.first_image_blob

        from PIL import Image
        import numpy as np
        blobs = []
        for path in images:
            array = np.array(Image.open(path).convert("RGB")).astype("float32") / 255.0
            import torch
            blobs.append(blob_of(torch.from_numpy(array)))

        inputs = wan_node["inputs"]
        models = module.models
        request = models.WanVideoRequest(
            model_version=inputs["model_version"],
            prompt="一句真实工作流里的提示词，用于异步链路验证。",
            resolution=inputs["resolution"],
            aspect_ratio=inputs["aspect_ratio"],
            duration=inputs["duration"],
            session_id="wan3-smoke",
            negative_prompt=inputs.get("negative_prompt", ""),
            enhance_prompt=inputs["enhance_prompt"],
            seed=None,
            super_resolution=inputs["super_resolution"],
            audio_generation=inputs["audio_generation"],
        )
        media = [(blob, "Image", "Reference") for blob in blobs]

        print("\n--- submit ---")
        call = adapter.submit(
            prompt_id="smoke-prompt", owner_id="user-smoke", node_id="17",
            list_index=0, operation_index=0, request=request, media=media,
        )
        print("state                  :", call["state"])
        print("provider_task_id       :", call["provider_task_id"])
        print("oss keys recorded      :", len(json.loads(call["input_refs"]).get("oss_keys") or []))
        print("provider POST count    :", STATE["created"])
        assert call["state"] == "polling", call["state"]
        assert STATE["created"] == 1, "must submit exactly once"

        print("\n--- submit twice (must not pay again) ---")
        again = adapter.submit(
            prompt_id="smoke-prompt", owner_id="user-smoke", node_id="17",
            list_index=0, operation_index=0, request=request, media=media,
        )
        print("provider POST count    :", STATE["created"])
        assert STATE["created"] == 1, "a repeated submit paid twice"
        assert again["state"] == "polling"

        print("\n--- poll while running ---")
        row = adapter.poll(call["call_id"])
        print("state                  :", row["state"], "| provider:", row["provider_state"])
        assert row["state"] == "polling"

        print("\n--- poll after the provider finishes ---")
        STATE["mode"] = "succeeded"
        row = adapter.poll(call["call_id"])
        print("state                  :", row["state"])
        refs = json.loads(row["result_refs"] or "{}")
        print("video_url              :", refs.get("video_url"))
        assert row["state"] == "succeeded"

        print("\n--- cleanup of uploaded reference media ---")
        keys = json.loads(row["input_refs"]).get("oss_keys") or []
        removed = adapter.cleanup_media(keys)
        print("objects removed        :", removed, "/", len(keys))
        print("provider GET count     :", STATE["queries"])
        print("\nRESULT: PASS")
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
