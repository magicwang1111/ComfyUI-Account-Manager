import importlib.util
import os
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cloud_calls = load("cloud_calls", ROOT / "utils" / "cloud_calls.py")
cloud_poller = load("cloud_poller", ROOT / "utils" / "cloud_poller.py")


class FakeAdapter:
    """Mirrors the real adapter: takes a lease, then closes the call."""

    def __init__(self, ledger, outcomes=None, raises=None):
        self.ledger = ledger
        self.outcomes = list(outcomes or [])
        self.raises = raises or {}
        self.polled = []

    def poll(self, call_id):
        self.polled.append(call_id)
        if call_id in self.raises:
            raise self.raises[call_id]
        self.ledger.take_lease(call_id, "poller", "polling")
        state = self.outcomes.pop(0) if self.outcomes else "polling"
        if state == "succeeded":
            return self.ledger.finish(call_id, True, {"video_url": "https://cdn/v.mp4"})
        if state == "failed":
            return self.ledger.finish(call_id, False, error="boom")
        return self.ledger.record_poll(call_id, 0, provider_state="RUNNING")


class CloudPollerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database = os.path.join(self.temp_dir.name, "scheduler.sqlite3")
        self.ledger = cloud_calls.CloudCallStore(self.database)

    def make_call(self, node_id="19", state="polling"):
        call = self.ledger.stage(
            prompt_id="p1",
            owner_id="user-a",
            node_id=node_id,
            list_index=0,
            operation_index=0,
            provider="opc",
            adapter_version="1",
            request_fingerprint=f"fp-{node_id}",
        )
        self.ledger.begin_submission(call["call_id"], "submitter")
        self.ledger.record_submitted(call["call_id"], f"task-{node_id}")
        if state == "receiving":
            self.ledger.take_lease(call["call_id"], "x", "receiving")
            with self._connect() as connection:
                connection.execute(
                    "UPDATE scheduler_cloud_calls SET lease_expires_at = ? WHERE call_id = ?",
                    (0, call["call_id"]),
                )
        return call

    def _connect(self):
        import sqlite3

        connection = sqlite3.connect(self.database, isolation_level=None, timeout=15)
        self.addCleanup(connection.close)
        return connection

    def test_a_finished_call_is_counted(self):
        first = self.make_call("19")
        second = self.make_call("22")
        adapter = FakeAdapter(self.ledger, outcomes=["succeeded", "failed"])
        poller = cloud_poller.CloudPoller(self.ledger, adapter)

        counts = poller.run_once()

        self.assertEqual(2, counts["due"])
        self.assertEqual(2, counts["finished"])
        self.assertEqual(0, counts["waiting"])
        self.assertEqual({first["call_id"], second["call_id"]}, set(adapter.polled))

    def test_a_call_still_running_is_counted_as_waiting(self):
        self.make_call("19")
        poller = cloud_poller.CloudPoller(self.ledger, FakeAdapter(self.ledger, outcomes=["polling"]))

        counts = poller.run_once()

        self.assertEqual(1, counts["waiting"])
        self.assertEqual(0, counts["finished"])

    def test_one_failing_call_does_not_stop_the_others(self):
        broken = self.make_call("19")
        healthy = self.make_call("22")
        adapter = FakeAdapter(
            self.ledger,
            outcomes=["succeeded"],
            raises={broken["call_id"]: RuntimeError("provider exploded")},
        )
        poller = cloud_poller.CloudPoller(self.ledger, adapter)

        counts = poller.run_once()

        self.assertEqual(1, counts["errors"])
        self.assertEqual(1, counts["finished"])
        self.assertIn(healthy["call_id"], adapter.polled)

    def test_nothing_due_means_no_work(self):
        poller = cloud_poller.CloudPoller(self.ledger, FakeAdapter(self.ledger))

        counts = poller.run_once()

        self.assertEqual(0, counts["due"])

    def test_a_finished_call_is_not_polled_again_next_round(self):
        self.make_call("19")
        adapter = FakeAdapter(self.ledger, outcomes=["succeeded"])
        poller = cloud_poller.CloudPoller(self.ledger, adapter)

        poller.run_once()
        second = poller.run_once()

        self.assertEqual(0, second["due"])
        self.assertEqual(1, len(adapter.polled))

    def test_the_worker_thread_runs_rounds_until_stopped(self):
        self.make_call("19")
        poller = cloud_poller.CloudPoller(self.ledger, FakeAdapter(self.ledger, outcomes=["succeeded"]), interval=1)
        seen = []
        stop = threading.Event()

        def on_round(counts):
            seen.append(counts)
            if len(seen) >= 2:
                stop.set()

        poller.serve(stop_event=stop, on_round=on_round)

        self.assertGreaterEqual(len(seen), 2)
        self.assertEqual(1, seen[0]["due"])
        self.assertEqual(0, seen[1]["due"])


if __name__ == "__main__":
    unittest.main()
