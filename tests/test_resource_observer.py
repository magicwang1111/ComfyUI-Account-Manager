import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


Scheduler = load("scheduler_store_observer", ROOT / "utils" / "scheduler_store.py").SchedulerStore
observer = load("resource_observer", ROOT / "tools" / "resource_observer.py")


class ObserverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        store = Scheduler(str(self.root / "scheduler.sqlite3"))
        store.enqueue((0, "p1", {}, {}, [], {}), "alice", 8180)
        checkpoints = self.root / "workflow_checkpoints" / "abc"
        checkpoints.mkdir(parents=True)
        (checkpoints / "manifest.json").write_bytes(b"[]" * 50)

    def test_a_sample_reads_queue_and_checkpoint_state(self):
        data = observer.sample(self.root, now=1000.0)
        self.assertEqual({"queued": 1}, data["jobs"])
        self.assertEqual(100, data["checkpoint_bytes"])
        self.assertEqual(1, data["checkpoint_files"])
        self.assertGreater(data["disk_free"], 0)
        self.assertEqual({}, data["cloud_calls"], "missing optional tables are tolerated")

    def test_observe_appends_samples_until_the_end_and_summarises_them(self):
        out = self.root / "obs.jsonl"
        clock = [0.0]
        observer.observe(str(out), hours=1 / 60, interval=20, root=self.root,
                         clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))

        lines = out.read_text(encoding="utf-8").splitlines()
        self.assertEqual(4, len(lines))  # t = 0, 20, 40, 60; the next would pass the end
        summary = observer.summarize(str(out))
        self.assertEqual(4, summary["samples"])
        self.assertEqual(0, summary["errors"])
        self.assertEqual(0.0, summary["scheduler_db_growth_mib"])

    def test_a_failing_sample_is_recorded_and_observation_continues(self):
        out = self.root / "obs.jsonl"
        os.rename(self.root / "scheduler.sqlite3", self.root / "moved.sqlite3")
        clock = [0.0]
        observer.observe(str(out), hours=1 / 120, interval=20, root=self.root,
                         clock=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s))
        rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(all("error" in row for row in rows))
        self.assertEqual({"samples": 0, "errors": len(rows)}, observer.summarize(str(out)))


if __name__ == "__main__":
    unittest.main()
