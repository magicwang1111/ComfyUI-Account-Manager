"""Submit one Seedance call through the real plugin client, in its own process.

Usage: seedance_fault_child.py <ledger.sqlite3> <plugin_dir> <base_url> <prompt_id> <mode>

mode:
  submit              submit normally and print the resulting ledger state
  die-before-post     exit after the intent is written, before the POST
  die-after-task-id   exit the moment Ark returned a task id, before the
                      ledger records it
  die-after-record    exit right after the task id was recorded

The process prints one JSON line with the outcome, unless it exits or is killed.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMFY_ROOT = ROOT.parents[1]
sys.path.insert(0, str(COMFY_ROOT))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main():
    database, plugin_dir, base_url, prompt_id, mode = sys.argv[1:6]
    timeout = int(os.environ.get("FAULT_REQUEST_TIMEOUT", "30"))
    cloud_calls = load("cloud_calls", ROOT / "utils" / "cloud_calls.py")
    adapter_module = load("seedance_adapter", ROOT / "utils" / "seedance_adapter.py")

    ledger = cloud_calls.CloudCallStore(database, lease_seconds=60)
    adapter = adapter_module.SeedanceAdapter(ledger, plugin_dir=plugin_dir, lease_owner=f"child-{os.getpid()}")
    client_module = adapter._package.client
    adapter._client = lambda: client_module.Client("fault-test", timeout=timeout, base_url=base_url)
    adapter._account_ref = lambda: "unit-account"

    if mode == "die-before-post":
        def die(*args, **kwargs):
            os._exit(9)
        ledger.mark_posting = die
    if mode == "die-after-task-id":
        def die(*args, **kwargs):
            os._exit(9)
        ledger.record_submitted = die

    payload = {"model": "doubao-seedance-2-5-260628", "content": [
        {"type": "text", "text": "SEG-ONE"},
        {"type": "image_url", "image_url": {"url": "asset://asset-1"}, "role": "reference_image"},
    ]}
    outcome = {"pid": os.getpid()}
    try:
        call = adapter.submit(prompt_id, "user-a", "29", 0, 0, "doubao-seedance-2-5-260628", payload, "ark")
        outcome.update(state=call["state"], task_id=call["provider_task_id"])
        if mode == "die-after-record":
            os._exit(9)
    except adapter_module.SeedanceSubmissionError as error:
        outcome.update(error=type(error).__name__, phase=error.phase, message=str(error))
    print(json.dumps(outcome), flush=True)


if __name__ == "__main__":
    main()
