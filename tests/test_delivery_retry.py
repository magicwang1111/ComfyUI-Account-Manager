"""Retrying the download of a paid result without generating it again."""

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


Scheduler = load("scheduler_store_dr", ROOT / "utils" / "scheduler_store.py").SchedulerStore
cloud_calls = load("cloud_calls_dr", ROOT / "utils" / "cloud_calls.py")
delivery = load("delivery_retry_dr", ROOT / "utils" / "delivery_retry.py")

DOWNLOAD_ERROR = ("execution_error", {
    "node_id": "2", "node_type": "Wan 3.0 API Preview Video",
    "exception_message": "Video download failed: connection reset",
})


class DeliveryRetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        database = os.path.join(self.temp.name, "scheduler.sqlite3")
        self.scheduler = Scheduler(database)
        self.ledger = cloud_calls.CloudCallStore(database)
        self.checkpoints = Path(self.temp.name) / "checkpoints"
        self.retry = delivery.DeliveryRetry(self.scheduler, self.ledger, self.checkpoints)

    def failed_job(self, prompt_id="p1", owner="alice", call_state="succeeded",
                   video_url="https://cdn.example/v.mp4", manifest=True):
        self.scheduler.enqueue((0, prompt_id, {}, {}, [], {}), owner, 8180)
        self.scheduler.claim(8180, 1)
        call = self.ledger.stage(prompt_id, owner, "1", 0, 0, "opc", "1", "fp")
        self.ledger.begin_submission(call["call_id"], "w")
        self.ledger.record_submitted(call["call_id"], "task-1")
        if call_state == "succeeded":
            self.ledger.finish(call["call_id"], True, {"video_url": video_url})
        self.scheduler.complete(prompt_id, 8180, False, error="download failed")
        if manifest:
            directory = self.checkpoints / hashlib.sha256(prompt_id.encode()).hexdigest()
            directory.mkdir(parents=True)
            (directory / "manifest.json").write_text("[]", encoding="utf-8")
        return call

    # -- recording -----------------------------------------------------------

    def test_direct_retry_yields_to_web_and_limits_queue(self):
        if __package__:
            from .test_direct_gate import gate, leases
        else:
            from test_direct_gate import gate, leases
        store = leases.PortLeases(Path(self.temp.name)/'port.db')
        store.initialize()
        guard = gate.ResourceGate(store, self.scheduler, self.temp.name)
        guard.initialize()
        guard.configure('admin', '', {'workers': 0, 'queued': 1})
        guard.metrics = dict(at=time.time(), cpu=1, memory=20, busy=1, psi=0, free=300, load=1, reserved=0)
        self.scheduler.resource_gate = guard
        for prompt in ('p1','p2'):
            self.failed_job(prompt)
            self.retry.record_failure(prompt, [DOWNLOAD_ERROR])
        self.retry.retry('p1', 'alice', direct=guard.config)
        self.assertEqual(self.scheduler.get_job('p1')['retry_source'],'api')
        self.assertIsNone(self.scheduler.get_job('p1')['request_source'])
        with self.assertRaisesRegex(delivery.DirectRefused, 'api_user_queue_full'):
            self.retry.retry('p2', 'alice', direct=guard.config)
        self.scheduler.enqueue((99,'web',{}, {}, [], {}),'bob',8180)
        with closing(self.scheduler._connect()) as db:
            self.assertFalse(guard.can_claim(db, 'alice'))
            guard.configure('admin', '', {'queued': 2})
            uploads = [guard.web('bob') for _ in range(4)]
            self.assertTrue(guard.can_claim(db, 'alice'))
            uploads.append(guard.web('bob'))
            self.assertFalse(guard.can_claim(db, 'alice'))
            for key in uploads:
                guard.finish(key,0)
        self.assertEqual(self.scheduler.claim(8180, 1)[1], 'web')
        self.scheduler.complete('web',8180,True)
        guard.blocked = 'api_cpu_busy'
        self.assertIsNone(self.scheduler.claim(8180,1))
        guard.blocked = None
        self.assertEqual(self.scheduler.claim(8180,1)[1], 'p1')

    def test_a_download_failure_after_a_paid_success_is_retryable(self):
        self.failed_job()
        row = self.retry.record_failure("p1", [("execution_start", {}), DOWNLOAD_ERROR])
        self.assertEqual(delivery.RETRYABLE, row["state"])
        self.assertEqual("alice", row["owner_id"])
        self.assertIn("p1", self.retry.retryable(["p1", "other"]))

    def test_a_failure_in_another_node_is_not_a_delivery_failure(self):
        self.failed_job()
        error = ("execution_error", {"node_id": "1", "node_type": "Wan 3.0 API Text To Video"})
        self.assertIsNone(self.retry.record_failure("p1", [error]))

    def test_a_prompt_with_an_unfinished_paid_call_is_not_retryable(self):
        self.failed_job(call_state="polling")
        self.assertIsNone(self.retry.record_failure("p1", [DOWNLOAD_ERROR]))

    def test_the_window_ends_before_the_signed_url_expires(self):
        expires = int(time.time()) + 3600
        self.failed_job(video_url=f"https://cdn.example/v.mp4?Expires={expires}&Signature=x")
        row = self.retry.record_failure("p1", [DOWNLOAD_ERROR])
        self.assertLessEqual(row["expires_at"], expires - 600)

    def test_failing_again_never_extends_the_window(self):
        self.failed_job()
        first = self.retry.record_failure("p1", [DOWNLOAD_ERROR])["expires_at"]
        time.sleep(0.01)
        second = self.retry.record_failure("p1", [DOWNLOAD_ERROR])["expires_at"]
        self.assertLessEqual(second, first)

    # -- retrying ------------------------------------------------------------

    def test_retry_requeues_the_same_prompt_once(self):
        self.failed_job()
        self.retry.record_failure("p1", [DOWNLOAD_ERROR])

        row = self.retry.retry("p1", "alice")

        self.assertEqual(delivery.REQUEUED, row["state"])
        self.assertEqual(1, row["retries"])
        job = self.scheduler.get_job("p1")
        self.assertEqual("queued", job["status"])
        self.assertIsNone(job["error"])
        with self.assertRaises(delivery.RetryRefused):
            self.retry.retry("p1", "alice")
        self.assertEqual({}, self.retry.retryable(["p1"]))

    def test_success_after_retry_is_recorded_and_a_new_failure_can_be_retried(self):
        self.failed_job()
        self.retry.record_failure("p1", [DOWNLOAD_ERROR])
        self.retry.retry("p1", "alice")
        self.retry.record_success("p1")
        self.assertEqual(delivery.DELIVERED, self.retry.get("p1")["state"])

    def test_only_the_owner_or_an_admin_may_retry(self):
        self.failed_job()
        self.retry.record_failure("p1", [DOWNLOAD_ERROR])
        with self.assertRaises(KeyError):
            self.retry.retry("p1", "mallory")
        self.assertEqual(delivery.REQUEUED, self.retry.retry("p1", "root", admin=True)["state"])

    def test_an_expired_window_is_refused_and_marked(self):
        self.failed_job()
        self.retry.record_failure("p1", [DOWNLOAD_ERROR])
        with closing(self.scheduler._connect()) as db:
            db.execute("UPDATE scheduler_delivery_retries SET expires_at = 1")
            db.commit()
        with self.assertRaises(delivery.RetryRefused):
            self.retry.retry("p1", "alice")
        self.assertEqual(delivery.EXPIRED, self.retry.get("p1")["state"])
        self.assertEqual("failed", self.scheduler.get_job("p1")["status"])

    def test_a_reclaimed_checkpoint_is_refused(self):
        self.failed_job(manifest=False)
        self.retry.record_failure("p1", [DOWNLOAD_ERROR])
        with self.assertRaisesRegex(delivery.RetryRefused, "检查点"):
            self.retry.retry("p1", "alice")
        self.assertEqual("failed", self.scheduler.get_job("p1")["status"])

    def test_a_paid_call_that_stopped_being_succeeded_is_refused(self):
        call = self.failed_job()
        self.retry.record_failure("p1", [DOWNLOAD_ERROR])
        with closing(self.scheduler._connect()) as db:
            db.execute("UPDATE scheduler_cloud_calls SET state='submission_unknown' WHERE call_id=?",
                       (call["call_id"],))
            db.commit()
        with self.assertRaisesRegex(delivery.RetryRefused, "付费"):
            self.retry.retry("p1", "alice")

    def test_a_job_that_is_no_longer_failed_is_refused(self):
        self.failed_job()
        self.retry.record_failure("p1", [DOWNLOAD_ERROR])
        with closing(self.scheduler._connect()) as db:
            db.execute("UPDATE scheduler_jobs SET status='completed' WHERE prompt_id='p1'")
            db.commit()
        with self.assertRaises(delivery.RetryRefused):
            self.retry.retry("p1", "alice")


if __name__ == "__main__":
    unittest.main()
