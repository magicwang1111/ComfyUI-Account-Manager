import importlib
import os
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from tests.test_wan_end_to_end import Server, core_nodes, execution

probe = importlib.import_module("e2e_am.recovery_probe")
scheduler = importlib.import_module("e2e_am.scheduler_store")
Access = importlib.import_module("e2e_am.access_control").AccessControl


class ProbeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, AM_WORKER_PROBE="1", AM_WORKER_OWNERSHIP="1",
                                     AM_WORKER_ISOLATE="1"))
        self.enterContext(patch.dict(core_nodes.NODE_CLASS_MAPPINGS, {probe.NAME: probe.WorkerProof}))
        store = scheduler.SchedulerStore(str(Path(temp.name) / "test.sqlite3"), 6)
        self.db = self.enterContext(closing(store._connect()))
        self.db.execute("CREATE TABLE scheduler_draining_workers(port INTEGER PRIMARY KEY)")
        # The prior worker must have exited. Low PIDs can belong to live kernel threads.
        exited_pid = 2**31 - 1  # Outside Linux pid_max, representable as pid_t.
        store.register_worker(8182, exited_pid, worker_epoch="old")
        store.quarantine(8182, exited_pid, "old", "dead")
        w = self.worker = scheduler.WorkerHeartbeat(store, 8182, 60, 120)
        w.start()
        self.addCleanup(w.stop)
        self.identity = w.port, w.pid, w.worker_epoch
        self.nonce = probe.request(self.db, self.identity, "old", time.time() + 60)
        self.access = Access.__new__(Access)
        self.access.scheduler = store
        self.access._claim_blocked = False
        self.access._active_claim = None
        self.access._worker_heartbeat = w

    def test_executor_and_release(self):
        item, key = self.access.user_queue_get(timeout=0)
        self.assertIsNone(probe.poll(self.worker, core_nodes.NODE_CLASS_MAPPINGS))
        executor = execution.PromptExecutor(Server(), cache_type=execution.CacheType.CLASSIC,
                                            cache_args={"ram": 0, "ram_inactive": 0})
        executor.execute(item[2], item[1], item[3], item[4])
        self.assertTrue(executor.success)
        status = execution.PromptQueue.ExecutionStatus("success", True, [])
        self.access.user_queue_task_done(key, executor.history_result, status)
        self.assertEqual(self.worker.store.quarantine_reason(8182), "dead")
        self.db.execute("BEGIN IMMEDIATE")
        probe.release(self.db, self.identity, self.nonce)
        self.db.commit()
        probe.poll(self.worker, core_nodes.NODE_CLASS_MAPPINGS)
        self.assertIsNone(self.worker.quarantine_reason)
        self.assertIsNone(self.worker.store.quarantine_reason(8182))
        self.assertFalse(self.db.execute("SELECT 1 FROM scheduler_jobs").fetchone())

    def test_pause_replay_and_forgery(self):
        self.db.execute("INSERT INTO scheduler_draining_workers VALUES(8182)")
        self.assertIsNone(self.access.user_queue_get(timeout=0))
        self.db.execute("DELETE FROM scheduler_draining_workers")
        self.assertIsNone(probe.poll(self.worker, {}))
        self.assertTrue(probe.poll(self.worker, core_nodes.NODE_CLASS_MAPPINGS))
        with self.assertRaises(RuntimeError):
            probe.request(self.db, self.identity, "old", time.time() + 60)
        probe.finish(self.worker, self.nonce, {}, execution.PromptQueue.ExecutionStatus("success", True, []))
        self.db.execute("BEGIN IMMEDIATE")
        with self.assertRaises(RuntimeError):
            probe.release(self.db, self.identity, self.nonce)
        self.db.rollback()
        self.assertEqual(self.worker.store.quarantine_reason(8182), "dead")
