"""Seedance submit/poll against a fake Ark, including real process exits.

Covers T03 (interrupted submission), T05 (stale lease writes), T06 (provider
errors and mixed providers) at the adapter and ledger level. Requires the
Seedance plugin checkout next to this repository, or
ACCOUNT_MANAGER_SEEDANCE_PLUGIN_DIR.
"""

import importlib.util
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
COMFY_ROOT = ROOT.parents[1]
sys.path.insert(0, str(COMFY_ROOT))
# The fake provider is local; a system proxy (Windows reads it from the
# registry) would turn "connection refused" into a proxy 502.
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"
sys.path.insert(0, str(TESTS))
from fake_ark import FakeArk  # noqa: E402

PLUGIN_DIR = os.environ.get("ACCOUNT_MANAGER_SEEDANCE_PLUGIN_DIR") or str(ROOT.parent / "ComfyUI-Seedance")
CHILD = TESTS / "seedance_fault_child.py"
MODEL = "doubao-seedance-2-5-260628"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


cloud_calls = load("cloud_calls_seedance", ROOT / "utils" / "cloud_calls.py")
adapter_module = load("seedance_adapter_tests", ROOT / "utils" / "seedance_adapter.py")
poller_module = load("cloud_poller_seedance", ROOT / "utils" / "cloud_poller.py")


def payload(text="SEG-ONE"):
    return {"model": MODEL, "content": [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": "asset://asset-1"}, "role": "reference_image"},
    ]}


def closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(os.path.isfile(os.path.join(PLUGIN_DIR, "py", "api", "video.py")),
                     "Seedance plugin checkout not found")
class SeedanceAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = os.path.join(self.temp.name, "scheduler.sqlite3")
        self.ledger = cloud_calls.CloudCallStore(self.database, lease_seconds=60)
        self.ark = FakeArk().__enter__()
        self.addCleanup(self.ark.__exit__)
        self.adapter = self.make_adapter("test-a")

    def make_adapter(self, owner, base_url=None):
        adapter = adapter_module.SeedanceAdapter(self.ledger, plugin_dir=PLUGIN_DIR, lease_owner=owner)
        client_module = adapter._package.client
        url = base_url or self.ark.base_url
        adapter._client = lambda: client_module.Client("unit", timeout=5, base_url=url)
        adapter._account_ref = lambda: "unit-account"
        adapter._next_poll = lambda call: 0
        return adapter

    def submit(self, adapter=None, prompt_id="p1", node_id="29", text="SEG-ONE"):
        return (adapter or self.adapter).submit(prompt_id, "alice", node_id, 0, 0, MODEL, payload(text), "ark",
                                                context={"model": MODEL})

    def expire_leases(self):
        with closing(self.ledger._connect()) as db:
            db.execute("UPDATE scheduler_cloud_calls SET lease_expires_at = 1 WHERE lease_expires_at IS NOT NULL")

    # -- submission outcomes -------------------------------------------------

    def test_a_submission_is_recorded_once_and_a_repeat_only_reads_the_ledger(self):
        call = self.submit()
        self.assertEqual("polling", call["state"])
        self.assertEqual("cgt-1", call["provider_task_id"])
        self.assertEqual("seedance_ark", call["provider"])
        again = self.submit()
        self.assertEqual(call["call_id"], again["call_id"])
        self.assertEqual(1, self.ark.posts)

    def test_two_nodes_with_identical_requests_are_two_paid_calls(self):
        self.submit(node_id="29")
        self.submit(node_id="33")
        self.assertEqual(2, self.ark.posts)

    def test_changed_inputs_at_the_same_position_stop_instead_of_resubmitting(self):
        self.submit(text="SEG-ONE")
        with self.assertRaises(cloud_calls.CloudCallConflict):
            self.submit(text="SEG-CHANGED")
        self.assertEqual(1, self.ark.posts)

    def test_a_definite_refusal_fails_the_call(self):
        self.ark.mode = "refuse"
        with self.assertRaises(adapter_module.SeedanceSubmissionRejected):
            self.submit()
        self.assertEqual("failed", self.ledger.by_prompt("p1")[0]["state"])

    def test_a_gateway_error_is_unknown_not_retried(self):
        self.ark.mode = "server_error"
        with self.assertRaises(adapter_module.SeedanceSubmissionUnknown):
            self.submit()
        self.assertEqual("submission_unknown", self.ledger.by_prompt("p1")[0]["state"])
        self.ark.mode = "ok"
        self.assertEqual("submission_unknown", self.submit()["state"], "a repeat only reads the ledger")
        self.assertEqual(1, self.ark.posts)

    def test_a_dropped_connection_after_the_post_is_unknown(self):
        self.ark.mode = "drop"
        with self.assertRaises(adapter_module.SeedanceSubmissionUnknown) as raised:
            self.submit()
        self.assertEqual("posting", raised.exception.phase)
        self.assertEqual(1, self.ark.posts)
        self.assertEqual("submission_unknown", self.ledger.by_prompt("p1")[0]["state"])

    def test_a_connection_that_never_opened_proves_nothing_was_sent(self):
        adapter = self.make_adapter("test-closed", base_url=f"http://127.0.0.1:{closed_port()}")
        with self.assertRaises(adapter_module.SeedanceSubmissionNotSent):
            self.submit(adapter)
        self.assertEqual("failed", self.ledger.by_prompt("p1")[0]["state"])

    def test_the_las_provider_is_not_split(self):
        with self.assertRaises(adapter_module.SeedanceNotSplittable):
            self.adapter.submit("p1", "alice", "29", 0, 0, MODEL, payload(), "las")
        self.assertEqual([], self.ledger.by_prompt("p1"))

    # -- T03: real process exits ---------------------------------------------

    def child(self, mode, prompt_id="p1"):
        env = dict(os.environ, FAULT_REQUEST_TIMEOUT="30", PYTHONIOENCODING="utf-8")
        process = subprocess.Popen(
            [sys.executable, str(CHILD), self.database, PLUGIN_DIR, self.ark.base_url, prompt_id, mode],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.addCleanup(lambda: process.poll() is None and process.kill())
        return process

    def outcome(self, process):
        out, err = process.communicate(timeout=60)
        lines = [line for line in out.decode("utf-8").splitlines() if line.startswith("{")]
        return json.loads(lines[-1]) if lines else {"exit": process.returncode, "stderr": err.decode()[-2000:]}

    def settle(self):
        return self.ledger.reconcile_interrupted(now=time.time() + 10 ** 6, providers=adapter_module.PROVIDERS)

    def assert_never_resent(self):
        posts = self.ark.posts
        try:
            row = self.submit()
        except Exception:
            row = None
        self.assertEqual(posts, self.ark.posts, "the same call position never pays again")
        return row

    def test_exit_before_the_post_is_proven_unsent(self):
        process = self.child("die-before-post")
        self.assertEqual(9, process.wait(60))
        self.assertEqual(0, self.ark.posts)
        settled = self.settle()
        self.assertEqual(["failed"], [row["state"] for row in settled])
        self.assertIn("未向供应商提交", settled[0]["error"])
        self.assert_never_resent()

    def test_kill_while_ark_holds_the_accepted_request_is_unknown(self):
        self.ark.mode = "hang"
        process = self.child("submit")
        self.assertTrue(self.ark.post_received.wait(30))
        process.kill()
        process.wait(30)
        self.assertEqual(1, self.ark.posts)
        settled = self.settle()
        self.assertEqual(["submission_unknown"], [row["state"] for row in settled])
        self.assert_never_resent()

    def test_exit_after_the_task_id_returned_but_before_it_was_recorded_is_unknown(self):
        process = self.child("die-after-task-id")
        self.assertEqual(9, process.wait(60))
        self.assertEqual(["cgt-1"], self.ark.accepted, "Ark did accept the task")
        settled = self.settle()
        self.assertEqual(["submission_unknown"], [row["state"] for row in settled])
        self.assert_never_resent()

    def test_exit_after_the_task_id_was_recorded_resumes_on_the_same_task(self):
        process = self.child("die-after-record")
        self.assertEqual(9, process.wait(60))
        call = self.ledger.by_prompt("p1")[0]
        self.assertEqual(("polling", "cgt-1"), (call["state"], call["provider_task_id"]))
        self.assertEqual([], self.settle(), "nothing to reconcile: the id is on record")
        self.ark.finish("cgt-1")
        other = self.make_adapter("test-b")
        self.assertEqual("succeeded", other.poll(call["call_id"])["state"])
        self.assert_never_resent()
        self.assertEqual(1, self.ark.posts)

    # -- T05: late writes from a lease that was taken over --------------------

    def test_a_late_result_from_an_expired_lease_does_not_overwrite_the_new_holder(self):
        call = self.submit()
        old = self.ledger.take_lease(call["call_id"], "poller-a", "polling")
        self.expire_leases()
        self.ark.finish("cgt-1")
        self.assertEqual("succeeded", self.make_adapter("poller-b").poll(call["call_id"])["state"])
        with self.assertRaises(cloud_calls.StaleLease):
            self.ledger.finish(call["call_id"], False, error="late failure",
                               lease=("poller-a", old["generation"]))
        row = self.ledger.get(call["call_id"])
        self.assertEqual("succeeded", row["state"])
        self.assertIsNone(row["error"])

    def test_two_pollers_racing_query_once_and_record_one_result(self):
        call = self.submit()
        self.ark.finish("cgt-1")
        first = self.make_adapter("poller-a")
        held = self.ledger.take_lease(call["call_id"], "poller-a", "polling")
        self.assertIsNotNone(held)
        self.assertEqual("polling", self.make_adapter("poller-b").poll(call["call_id"])["state"],
                         "the lease holder is the only one allowed to query")
        self.assertEqual({}, self.ark.queries)
        self.assertEqual("succeeded", first._poll_held(held, ("poller-a", held["generation"]))["state"])
        self.assertEqual({"cgt-1": 1}, self.ark.queries)

    # -- T06: provider answers -------------------------------------------------

    def poll(self, call):
        return self.adapter.poll(call["call_id"])

    def test_throttling_and_server_errors_back_off_then_succeed(self):
        call = self.submit()
        self.assertEqual("running", self.poll(call)["provider_state"])
        self.ark.finish("cgt-1")
        self.ark.query_errors = [429, 503]
        first = self.poll(call)
        self.assertEqual("polling", first["state"])
        self.assertIn("429", first["error"])
        self.assertIn("503", self.poll(call)["error"])
        done = self.poll(call)
        self.assertEqual("succeeded", done["state"])
        self.assertEqual("succeeded", done["provider_state"])
        refs = adapter_module.result_refs(done)
        self.assertTrue(refs["video_url"].endswith("/media/cgt-1.mp4"))
        self.assertEqual(1000, refs["task_info"]["usage"]["total_tokens"])

    def test_missing_video_url_does_not_hide_provider_success(self):
        call = self.submit()
        self.ark.finish("cgt-1")
        with patch.object(self.adapter._package.video, "extract_result_video_url", side_effect=ValueError("missing URL")):
            row = self.poll(call)
        self.assertEqual("failed", row["state"])
        self.assertEqual("succeeded", row["provider_state"])
        self.assertIn("missing URL", row["error"])

    def test_terminal_provider_states_close_with_their_reason(self):
        for index, status in enumerate(("failed", "cancelled", "expired")):
            call = self.submit(prompt_id=f"p-{status}")
            self.ark.finish(call["provider_task_id"], status)
            row = self.poll(call)
            self.assertEqual("failed", row["state"], status)
            self.assertEqual(status, row["provider_state"])
            self.assertTrue(row["error"].startswith(status), row["error"])
        self.assertIn("rejected by review", self.ledger.by_prompt("p-failed")[0]["error"])

    def test_an_unknown_status_keeps_polling_until_the_open_limit(self):
        call = self.submit()
        self.ark.finish("cgt-1", "mystery")
        row = self.poll(call)
        self.assertEqual("polling", row["state"])
        self.assertIn("mystery", row["error"])
        self.adapter.max_open_seconds = 0
        row = self.poll(call)
        self.assertEqual("failed", row["state"])
        self.assertIn("仍可能计费", row["error"])

    def test_a_task_ark_does_not_know_fails_instead_of_spinning(self):
        call = self.submit()
        with closing(self.ledger._connect()) as db:
            db.execute("UPDATE scheduler_cloud_calls SET provider_task_id='cgt-missing'")
        self.assertEqual("failed", self.poll(call)["state"])

    def test_each_poller_only_sees_its_own_provider_and_is_not_starved(self):
        for index in range(60):
            row = self.ledger.stage(f"wan-{index}", "bob", "19", 0, 0, "opc", "1", f"fp{index}")
            started = self.ledger.begin_submission(row["call_id"], "w")
            self.ledger.record_submitted(row["call_id"], f"wan-task-{index}", lease=("w", started["generation"]))
        call = self.submit()
        self.ark.finish("cgt-1")

        class Untouchable:
            def poll(self, call_id):
                raise AssertionError("a Seedance poller must never hand a Wan call to the wrong adapter")

        self.assertEqual(["seedance_ark"], [row["provider"] for row in
                                            self.ledger.pollable(limit=50, providers=adapter_module.PROVIDERS)])
        counts = poller_module.CloudPoller(self.ledger, self.adapter, batch=50,
                                           providers=adapter_module.PROVIDERS).run_once()
        self.assertEqual((1, 1), (counts["due"], counts["finished"]))
        self.assertEqual("succeeded", self.ledger.get(call["call_id"])["state"])
        wan_due = self.ledger.pollable(limit=100, providers=("opc", "bailian", "kuaizi", "vapeur"))
        self.assertEqual(60, len(wan_due))
        self.assertEqual({"opc"}, {row["provider"] for row in wan_due})
        poller_module.CloudPoller(self.ledger, Untouchable(), providers=()).run_once()


if __name__ == "__main__":
    unittest.main()
