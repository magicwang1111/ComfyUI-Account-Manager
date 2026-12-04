"""Submit one Wan call through the real plugin client, in its own process.

Usage: fault_child.py <ledger.sqlite3> <plugin_dir> <base_url> <prompt_id> <mode>

mode:
  submit              submit normally and print the resulting ledger state
  die-after-task-id   exit the process the moment the provider returned a task
                      id, before the ledger records it (a database write that
                      never happened)

The process prints one JSON line with the outcome, unless it is killed.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def main():
    database, plugin_dir, base_url, prompt_id, mode = sys.argv[1:6]
    timeout = float(os.environ.get("FAULT_REQUEST_TIMEOUT", "30"))
    cloud_calls = load("cloud_calls", ROOT / "utils" / "cloud_calls.py")
    wan_adapter = load("wan_adapter", ROOT / "utils" / "wan_adapter.py")

    ledger = cloud_calls.CloudCallStore(database, lease_seconds=60)
    adapter = wan_adapter.WanAdapter(ledger, plugin_dir=plugin_dir, lease_owner=f"child-{os.getpid()}")
    package = adapter._package
    opc = package.module("opc")
    settings = package.config.OpcConfig(
        api_key="fault-test", base_url=base_url, poll_interval=1,
        request_timeout=timeout, max_wait_seconds=3600,
    )
    adapter.provider = lambda: "opc"
    adapter._client = lambda provider: (opc.OpcClient(settings), settings)
    adapter._account_ref = lambda provider: "fault-account"

    if mode == "die-after-task-id":
        def die(call_id, task_id, **kwargs):
            os._exit(9)
        ledger.record_submitted = die

    request = package.models.WanVideoRequest("3.0", "a cat", "720P", "16:9", 5, "fault-session")
    outcome = {"pid": os.getpid()}
    try:
        call = adapter.submit(prompt_id, "user-a", "19", 0, 0, request, prompt_required=True)
        outcome.update(state=call["state"], task_id=call["provider_task_id"])
    except wan_adapter.WanSubmissionError as error:
        outcome.update(error=type(error).__name__, phase=error.phase, message=str(error))
    print(json.dumps(outcome), flush=True)


if __name__ == "__main__":
    main()
