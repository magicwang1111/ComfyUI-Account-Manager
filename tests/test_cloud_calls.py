import importlib.util
import os
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

module_path = Path(__file__).parents[1] / "utils" / "cloud_calls.py"
spec = importlib.util.spec_from_file_location("cloud_calls", module_path)
cloud_calls = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud_calls)

CloudCallStore = cloud_calls.CloudCallStore
CloudCallConflict = cloud_calls.CloudCallConflict


class CloudCallStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = os.path.join(self.temp_dir.name, "scheduler.sqlite3")
        self.store = CloudCallStore(self.database)
        self._open = []

    def test_idle_reconciliation_does_not_attempt_writer(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.execute('BEGIN IMMEDIATE')
            self.store.busy_timeout_ms = 20
            self.assertEqual(self.store.reconcile_interrupted(), [])

    def tearDown(self):
        # Close handles before the temporary directory, otherwise Windows
        # refuses to unlink a database file that is still open.
        for connection in self._open:
            connection.close()
        self.temp_dir.cleanup()

    def stage(self, **overrides):
        fields = dict(
            prompt_id="p1",
            owner_id="user-a",
            node_id="19",
            list_index=0,
            operation_index=0,
            provider="wan-opc",
            adapter_version="1",
            request_fingerprint="fp-1",
            input_refs={"image": "/out/ref.png"},
        )
        fields.update(overrides)
        return self.store.stage(**fields)

    def test_an_old_ledger_gains_the_submit_phase_column(self):
        legacy = os.path.join(self.temp_dir.name, "legacy.sqlite3")
        connection = sqlite3.connect(legacy)
        connection.execute(
            "CREATE TABLE scheduler_cloud_calls (call_id TEXT PRIMARY KEY, prompt_id TEXT NOT NULL, "
            "owner_id TEXT NOT NULL, node_id TEXT NOT NULL, list_index INTEGER NOT NULL, "
            "operation_index INTEGER NOT NULL, provider TEXT NOT NULL, adapter_version TEXT NOT NULL, "
            "request_fingerprint TEXT NOT NULL, input_refs TEXT, state TEXT NOT NULL, provider_state TEXT, "
            "provider_task_id TEXT, result_refs TEXT, error TEXT, reconcile_reason TEXT, lease_owner TEXT, "
            "lease_expires_at REAL, generation INTEGER NOT NULL DEFAULT 0, next_poll_at REAL, "
            "poll_attempts INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL, "
            "UNIQUE (prompt_id, node_id, list_index, operation_index))"
        )
        connection.execute(
            "INSERT INTO scheduler_cloud_calls VALUES ('old', 'p0', 'u', '1', 0, 0, 'opc', '1', 'fp', '{}', "
            "'submitting', NULL, NULL, NULL, NULL, NULL, 'gone', 1, 1, NULL, 0, 1, 1)"
        )
        connection.commit()
        connection.close()

        store = CloudCallStore(legacy)
        CloudCallStore(legacy)  # a second instance migrating again is harmless

        self.assertIsNone(store.get("old")["submit_phase"])
        # A row from before phases existed is treated as possibly posted.
        settled = store.reconcile_interrupted()
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, settled[0]["state"])

    def test_stage_refuses_different_owner_or_provider(self):
        self.stage()
        for fields in (dict(owner_id="user-b"), dict(provider="other")):
            with self.assertRaises(cloud_calls.CloudCallConflict):
                self.stage(**fields)

    def test_concurrent_senders_have_one_preparation_and_one_post(self):
        from concurrent.futures import ThreadPoolExecutor
        call_id = self.stage()["call_id"]
        def attempt(action):
            try:
                action(call_id, "same-process")
                return 1
            except ValueError:
                return 0
        with ThreadPoolExecutor(max_workers=4) as pool:
            for action in (self.store.begin_submission, self.store.mark_posting):
                self.assertEqual(sum(pool.map(attempt, [action] * 8)), 1)
        with self.assertRaises(ValueError):
            self.store.begin_submission(call_id, "replacement")

    def test_claim_loss_during_preparation_stops_paid_send(self):
        from pathlib import Path
        import importlib.util
        path = Path(__file__).parents[1] / "utils" / "scheduler_store.py"
        spec = importlib.util.spec_from_file_location("claim_scheduler", path)
        scheduler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scheduler)
        jobs = scheduler.SchedulerStore(self.database)
        jobs.enqueue((0, "p1", {}, {}, [], {}), "user-a", 8180)
        _, claim = jobs.claim(8180, 100, with_claim=True)
        self.store.active_claim = lambda: ("p1", claim)
        call_id = self.stage()["call_id"]
        self.store.begin_submission(call_id, "sender")
        jobs.register_worker(8180, 200)
        with self.assertRaises(cloud_calls.StaleLease):
            self.store.mark_posting(call_id, "sender")
        self.assertEqual(self.store.get(call_id)["submit_phase"], cloud_calls.PHASE_PREPARING)

    def test_submission_phases_follow_the_paid_request(self):
        call = self.stage()
        self.assertEqual(cloud_calls.PHASE_PREPARING,
                         self.store.begin_submission(call["call_id"], "w1")["submit_phase"])
        self.assertEqual(cloud_calls.PHASE_POSTING,
                         self.store.mark_posting(call["call_id"], "w1")["submit_phase"])
        self.assertEqual(cloud_calls.PHASE_POSTED,
                         self.store.record_submitted(call["call_id"], "task")["submit_phase"])

    def test_only_the_lease_holder_may_send_the_paid_request(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "w1")

        with self.assertRaises(ValueError):
            self.store.mark_posting(call["call_id"], "w2")

    def test_interrupted_submissions_are_settled_only_after_the_lease_expires(self):
        unsent = self.stage(node_id="19")
        posting = self.stage(node_id="22")
        self.store.begin_submission(unsent["call_id"], "w")
        self.store.begin_submission(posting["call_id"], "w")
        self.store.mark_posting(posting["call_id"], "w")

        self.assertEqual([], self.store.reconcile_interrupted())
        settled = {row["call_id"]: row for row in self.store.reconcile_interrupted(now=time.time() + 10**6)}

        self.assertEqual(cloud_calls.FAILED, settled[unsent["call_id"]]["state"])
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, settled[posting["call_id"]]["state"])
        with self.assertRaises(ValueError):
            self.store.begin_submission(posting["call_id"], "w")

    def test_an_unknown_call_settles_the_prompt_for_resume(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "w")
        self.assertEqual([], self.store.prompts_ready_to_resume())

        self.store.record_submission_unknown(call["call_id"], "lost response")

        self.assertEqual(["p1"], self.store.prompts_ready_to_resume())

    # -- P0-C: lease generations ---------------------------------------------

    def polling_call(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "submitter")
        return self.store.record_submitted(call["call_id"], "task-1")

    def take_over(self, call_id):
        """A takes the lease, it expires, B takes it."""
        a = self.store.take_lease(call_id, "A", "polling")
        with closing(self.store._connect()) as db:
            db.execute("UPDATE scheduler_cloud_calls SET lease_expires_at = 1 WHERE call_id = ?", (call_id,))
        b = self.store.take_lease(call_id, "B", "polling")
        return ("A", a["generation"]), ("B", b["generation"])

    def test_taking_a_lease_starts_a_new_generation(self):
        call = self.polling_call()
        a, b = self.take_over(call["call_id"])
        self.assertGreater(b[1], a[1])

    def test_an_expired_holder_cannot_finish_over_the_new_holder(self):
        call = self.polling_call()
        a, b = self.take_over(call["call_id"])

        with self.assertRaises(cloud_calls.StaleLease):
            self.store.finish(call["call_id"], False, error="late timeout", lease=a)
        self.assertEqual(cloud_calls.POLLING, self.store.get(call["call_id"])["state"])

        done = self.store.finish(call["call_id"], True, {"video_url": "https://cdn/v.mp4"}, lease=b)
        self.assertEqual(cloud_calls.SUCCEEDED, done["state"])

    def test_an_expired_holder_cannot_overwrite_poll_state(self):
        call = self.polling_call()
        a, b = self.take_over(call["call_id"])

        with self.assertRaises(cloud_calls.StaleLease):
            self.store.record_poll(call["call_id"], 0, provider_state="FAILED", lease=a)
        row = self.store.get(call["call_id"])
        self.assertEqual("B", row["lease_owner"], "the new holder keeps its lease")
        self.assertEqual(0, row["poll_attempts"])

    def test_a_late_task_id_is_kept_without_reviving_the_call(self):
        call = self.stage()
        started = self.store.begin_submission(call["call_id"], "A")
        self.store.mark_posting(call["call_id"], "A", started["generation"])
        self.store.reconcile_interrupted(now=time.time() + 10**6)

        with self.assertRaises(cloud_calls.StaleLease):
            self.store.record_submitted(call["call_id"], "task-late", lease=("A", started["generation"]))

        row = self.store.get(call["call_id"])
        self.assertEqual(cloud_calls.SUBMISSION_UNKNOWN, row["state"])
        self.assertEqual("task-late", row["provider_task_id"])
        self.assertIn("task-late", row["reconcile_reason"])

    def test_a_late_task_id_never_replaces_a_known_one(self):
        call = self.polling_call()
        with self.assertRaises(cloud_calls.StaleLease):
            self.store.record_submitted(call["call_id"], "other", lease=("A", 0))
        self.assertEqual("task-1", self.store.get(call["call_id"])["provider_task_id"])

    def test_stale_lease_is_a_value_error_for_older_handlers(self):
        self.assertTrue(issubclass(cloud_calls.StaleLease, ValueError))

    def test_staging_twice_at_the_same_position_returns_the_same_call(self):
        first = self.stage()
        second = self.stage()

        self.assertEqual(first["call_id"], second["call_id"])
        self.assertEqual(cloud_calls.STAGED, second["state"])

    def test_staging_a_different_fingerprint_at_the_same_position_stops(self):
        self.stage()

        with self.assertRaises(CloudCallConflict):
            self.stage(request_fingerprint="fp-2")

    def test_two_branches_of_one_prompt_are_separate_calls(self):
        first = self.stage(node_id="19")
        second = self.stage(node_id="22")

        self.assertNotEqual(first["call_id"], second["call_id"])
        self.assertEqual(2, len(self.store.by_prompt("p1")))

    def test_a_batch_index_makes_a_separate_call(self):
        first = self.stage(list_index=0)
        second = self.stage(list_index=1)

        self.assertNotEqual(first["call_id"], second["call_id"])

    def test_submission_intent_is_written_before_the_request(self):
        call = self.stage()

        submitting = self.store.begin_submission(call["call_id"], "worker-1")

        self.assertEqual(cloud_calls.SUBMITTING, submitting["state"])
        self.assertEqual("worker-1", submitting["lease_owner"])
        self.assertEqual(1, submitting["generation"])
        self.assertIsNotNone(submitting["lease_expires_at"])

    def test_a_submitted_call_cannot_be_submitted_again(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submitted(call["call_id"], "task-abc")

        with self.assertRaises(ValueError):
            self.store.begin_submission(call["call_id"], "worker-2")

    def test_an_unknown_submission_cannot_be_resubmitted(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submission_unknown(call["call_id"], "进程在落库前退出")

        with self.assertRaises(ValueError):
            self.store.begin_submission(call["call_id"], "worker-1")
        unknown = self.store.needs_reconcile()
        self.assertEqual([call["call_id"]], [row["call_id"] for row in unknown])

    def test_record_submitted_requires_submitting_state(self):
        call = self.stage()

        with self.assertRaises(ValueError):
            self.store.record_submitted(call["call_id"], "task-abc")

    def test_expired_lease_can_be_taken_over_for_polling(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submitted(call["call_id"], "task-abc")
        with self._connect() as connection:
            connection.execute(
                "UPDATE scheduler_cloud_calls SET lease_expires_at = ? WHERE call_id = ?",
                (time.time() - 5, call["call_id"]),
            )

        taken = self.store.take_lease(call["call_id"], "worker-2", cloud_calls.RECEIVING)

        self.assertIsNotNone(taken)
        self.assertEqual("worker-2", taken["lease_owner"])

    def test_a_live_lease_is_not_stolen(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submitted(call["call_id"], "task-abc")
        self.store.take_lease(call["call_id"], "worker-1", cloud_calls.RECEIVING)

        self.assertIsNone(self.store.take_lease(call["call_id"], "worker-2", cloud_calls.RECEIVING))

    def test_pollable_only_returns_due_calls_without_a_live_lease(self):
        due = self.stage(node_id="19")
        self.store.begin_submission(due["call_id"], "worker-1")
        self.store.record_submitted(due["call_id"], "task-1")

        later = self.stage(node_id="22")
        self.store.begin_submission(later["call_id"], "worker-1")
        self.store.record_submitted(later["call_id"], "task-2")
        with self._connect() as connection:
            connection.execute(
                "UPDATE scheduler_cloud_calls SET next_poll_at = ?, lease_expires_at = ? WHERE call_id = ?",
                (time.time() + 600, time.time() + 600, later["call_id"]),
            )

        pollable = self.store.pollable()

        self.assertEqual([due["call_id"]], [row["call_id"] for row in pollable])

    def test_polling_records_backoff_and_provider_state(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submitted(call["call_id"], "task-abc")
        self.store.take_lease(call["call_id"], "worker-1", cloud_calls.POLLING)

        self.store.record_poll(call["call_id"], time.time() + 10, provider_state="processing")

        row = self.store.get(call["call_id"])
        self.assertEqual(cloud_calls.POLLING, row["state"])
        self.assertEqual(1, row["poll_attempts"])

    def test_success_stores_result_refs_and_releases_the_lease(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submitted(call["call_id"], "task-abc")

        done = self.store.finish(call["call_id"], True, {"video": "/out/seg1.mp4"})

        self.assertEqual(cloud_calls.SUCCEEDED, done["state"])
        self.assertIn("seg1.mp4", done["result_refs"])
        self.assertIsNone(done["lease_owner"])

    def test_a_terminal_call_cannot_be_finished_twice(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submitted(call["call_id"], "task-abc")
        self.store.finish(call["call_id"], True, {"video": "/out/seg1.mp4"})

        with self.assertRaises(ValueError):
            self.store.finish(call["call_id"], True, {"video": "/out/seg1.mp4"})

    def test_a_finished_call_is_never_pollable(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submitted(call["call_id"], "task-abc")
        self.store.finish(call["call_id"], True, {"video": "/out/seg1.mp4"})

        self.assertEqual([], self.store.pollable())

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database, isolation_level=None, timeout=15)
        connection.row_factory = sqlite3.Row
        self._open.append(connection)
        return connection

    def test_state_survives_a_reopen(self):
        call = self.stage()
        self.store.begin_submission(call["call_id"], "worker-1")
        self.store.record_submitted(call["call_id"], "task-abc")

        reopened = CloudCallStore(self.database)

        row = reopened.get(call["call_id"])
        self.assertEqual(cloud_calls.POLLING, row["state"])
        self.assertEqual("task-abc", row["provider_task_id"])


if __name__ == "__main__":
    unittest.main()
