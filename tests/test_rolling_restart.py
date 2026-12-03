import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


Scheduler = load('scheduler_store', ROOT / 'utils' / 'scheduler_store.py').SchedulerStore
drain = load('rolling_restart', ROOT / 'tools' / 'rolling_restart_idle.py').drain_workers


class DrainTests(unittest.TestCase):
    def test_drain_preserves_running_job_and_blocks_only_new_claims(self):
        with tempfile.TemporaryDirectory() as root:
            database = Path(root) / 'scheduler.db'
            store = Scheduler(database)
            for p in ('running', 'queued'):
                store.enqueue((0, p, {}, {}, [], {}), 'user', 8180)
            self.assertIsNotNone(store.claim(8180, 1))
            drain(database, [8180], True)
            self.assertEqual(store.get_job('running')['status'], 'running')
            store.complete('running', 8180, True)
            self.assertIsNone(store.claim(8180, 1))
            self.assertEqual(store.get_job('queued')['status'], 'queued')
            drain(database, [8180], False)
            self.assertIsNotNone(store.claim(8180, 2))


if __name__ == '__main__':
    unittest.main()
