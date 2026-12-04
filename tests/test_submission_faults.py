"""Fault injection for paid Wan submissions with real process exits.

The real Wan plugin client talks to a local fake provider that counts every
paid POST. Each scenario breaks the submission somewhere between "intent
written" and "task id recorded", then checks that the provider saw exactly one
POST, the ledger ends in a state nobody resubmits from, and a later attempt at
the same call position never pays again.

Requires the Wan plugin checkout: ACCOUNT_MANAGER_WAN_PLUGIN_DIR, or a
ComfyUI-Wan3.0-API directory next to this repository.
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fault_provider import FakeProvider  # noqa: E402

PLUGIN_DIR = os.environ.get("ACCOUNT_MANAGER_WAN_PLUGIN_DIR") or str(ROOT.parent / "ComfyUI-Wan3.0-API")
CHILD = Path(__file__).resolve().parent / "fault_child.py"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cloud_calls = load("cloud_calls_faults", ROOT / "utils" / "cloud_calls.py")


@unittest.skipUnless(os.path.isfile(os.path.join(PLUGIN_DIR, "opc.py")), "Wan plugin checkout not found")
class SubmissionFaultTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database = os.path.join(self.temp_dir.name, "scheduler.sqlite3")
        self.ledger = cloud_calls.CloudCallStore(self.database, lease_seconds=60)
        self.provider = FakeProvider().__enter__()
        self.addCleanup(self.provider.__exit__)

    def child(self, mode="submit", prompt_id="p1", timeout=30):
        env = dict(os.environ, FAULT_REQUEST_TIMEOUT=str(timeout), PYTHONIOENCODING="utf-8")
        process = subprocess.Popen(
            [sys.executable, str(CHILD), self.database, PLUGIN_DIR, self.provider.base_url, prompt_id, mode],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        self.addCleanup(lambda: process.poll() is None and process.kill())
        return process

    def finish(self, process):
        out, err = process.communicate(timeout=60)
        lines = [line for line in out.decode("utf-8").splitlines() if line.startswith("{")]
        self.assertTrue(lines, err.decode("utf-8", "replace"))
        return process.returncode, json.loads(lines[-1])

    def row(self, prompt_id="p1"):
        rows = self.ledger.by_prompt(prompt_id)
        self.assertEqual(1, len(rows))
        return rows[0]

    def expire_leases(self):
        return self.ledger.reconcile_interrupted(now=time.time() + 10**6)

    def assert_never_pays_again(self, prompt_id="p1"):
        posts = self.provider.posts
        self.provider.mode = "ok"
        _, outcome = self.finish(self.child(prompt_id=prompt_id))
        self.assertEqual(posts, self.provider.posts, "a later attempt sent another paid POST")
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, outcome.get("state"), outcome)

    # -- scenarios --------------------------------------------------------

    def test_normal_submission_posts_once(self):
        code, outcome = self.finish(self.child())

        self.assertEqual(0, code)
        self.assertEqual(cloud_calls.POLLING, outcome["state"])
        self.assertEqual("task-1", outcome["task_id"])
        self.assertEqual(1, self.provider.posts)
        _, again = self.finish(self.child())
        self.assertEqual("task-1", again["task_id"])
        self.assertEqual(1, self.provider.posts)

    def test_process_killed_while_the_post_is_in_flight(self):
        self.provider.mode = "hang"
        process = self.child()
        self.assertTrue(self.provider.post_received.wait(30), "child never posted")
        process.kill()
        process.communicate(timeout=30)
        self.provider.release.set()

        row = self.row()
        self.assertEqual(cloud_calls.SUBMITTING, row["state"])
        self.assertEqual(cloud_calls.PHASE_POSTING, row["submit_phase"])
        settled = self.expire_leases()
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, settled[0]["state"])
        self.assertEqual(1, self.provider.posts)
        self.assert_never_pays_again()

    def test_provider_accepts_then_drops_the_connection(self):
        self.provider.mode = "drop"

        code, outcome = self.finish(self.child())

        self.assertEqual(0, code)
        self.assertEqual("WanSubmissionUnknown", outcome["error"], outcome)
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, self.row()["state"])
        self.assertEqual(1, self.provider.posts)
        self.assert_never_pays_again()

    def test_post_times_out(self):
        self.provider.delay = 5

        _, outcome = self.finish(self.child(timeout=1))

        self.assertEqual("WanSubmissionUnknown", outcome["error"], outcome)
        self.assertEqual(1, self.provider.posts)
        self.assert_never_pays_again()

    def test_task_id_returned_but_the_process_dies_before_it_is_recorded(self):
        code, _ = self.finish_killed(self.child(mode="die-after-task-id"))

        self.assertEqual(9, code)
        self.assertEqual(["task-1"], self.provider.accepted, "the provider did accept and bill it")
        row = self.row()
        self.assertEqual(cloud_calls.SUBMITTING, row["state"])
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, self.expire_leases()[0]["state"])
        self.assert_never_pays_again()

    def test_a_definite_refusal_fails_without_resubmitting(self):
        self.provider.mode = "refuse"

        _, outcome = self.finish(self.child())

        self.assertEqual("WanSubmissionRejected", outcome["error"], outcome)
        self.assertEqual(cloud_calls.FAILED, self.row()["state"])
        self.provider.mode = "ok"
        _, again = self.finish(self.child())
        self.assertEqual(cloud_calls.FAILED, again["state"])
        self.assertEqual(1, self.provider.posts)

    def test_a_late_task_id_after_takeover_is_kept_as_evidence_only(self):
        # A posts and hangs; its lease expires and the row is settled as
        # unknown; then the provider answers A with a task id.
        self.provider.mode = "hang"
        process = self.child()
        self.assertTrue(self.provider.post_received.wait(30), "child never posted")
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, self.expire_leases()[0]["state"])

        self.provider.release.set()
        code, outcome = self.finish(process)

        self.assertEqual(0, code)
        self.assertEqual("WanSubmissionUnknown", outcome["error"], outcome)
        row = self.row()
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, row["state"], "a late write must not revive the call")
        self.assertEqual("task-1", row["provider_task_id"])
        self.assertIn("task-1", row["reconcile_reason"])
        self.assertEqual(1, self.provider.posts)
        self.assert_never_pays_again()

    def test_process_killed_before_the_post_fails_cleanly(self):
        # Intent written, POST never sent: simulate by starting a submission
        # in this process and abandoning it, as a killed worker would.
        call = self.ledger.stage("p9", "user-a", "19", 0, 0, "opc", "1", "fp")
        self.ledger.begin_submission(call["call_id"], "killed-worker")

        settled = self.expire_leases()

        self.assertEqual(cloud_calls.FAILED, settled[0]["state"])
        self.assertEqual(0, self.provider.posts)

    def finish_killed(self, process):
        out, err = process.communicate(timeout=60)
        return process.returncode, out


if __name__ == "__main__":
    unittest.main()
