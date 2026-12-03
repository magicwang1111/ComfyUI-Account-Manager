import importlib.util
import os
import sqlite3
import tempfile
import time
import unittest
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
