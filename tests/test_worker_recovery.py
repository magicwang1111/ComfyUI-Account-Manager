import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from .resource_test_support import module, ops

r = module("recovery", "tools/worker_recovery.py")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = self.root = Path(temp.name)
        self.args = SimpleNamespace(root=root, state_dir=root, monitor_dir=root, ports=[8182],
                                    report=root / "log", dry_run=True, approved_by=None)
        (root / "config.json").write_text("{}")
        self.db = self.enterContext(closing(sqlite3.connect(root / "scheduler.sqlite3", isolation_level=None)))
        self.db.executescript("""
            CREATE TABLE scheduler_workers(port PRIMARY KEY,pid,worker_epoch,last_heartbeat,
                quarantine_reason,quarantine_epoch,active_prompt_id,claim_id);
            CREATE TABLE scheduler_draining_workers(port);
            CREATE TABLE scheduler_jobs(status);
            CREATE TABLE scheduler_cloud_calls(state);
            CREATE TABLE scheduler_cloud_tasks(cloud_status);
            CREATE TABLE scheduler_api_recovery(state);
            ATTACH '""" + (root / "history.sqlite3").as_posix() + """' AS h;
            CREATE TABLE h.pending_history(id);
            ATTACH '""" + (root / "agent_tasks.sqlite3").as_posix() + """' AS a;
            CREATE TABLE a.agent_tasks(state);
        """)
        self.db.execute("INSERT INTO scheduler_workers VALUES(8182,12,'old',?,'dead','old',NULL,NULL)",
                        (time.time(),))
        self.identity = 8182, 12, "old"
        self.sample = dict(status="dead", pid=12, worker_epoch="old", lifecycle="12:34",
                           sequence=1, at=time.time()-10, quarantine_reason="dead",
                           started_at=time.time()-500, probe_enabled=True)
        self.c = r.Controller(self.args, ops)
        self.enterContext(patch.object(ops.metrics, "process_ids", return_value={8182: [12]}))
        self.enterContext(patch.object(ops, "record"))
        self.enterContext(patch.object(ops.rolling, "http_health", return_value=(True, "")))

    def test_two_distinct_samples(self):
        first, ok = r.confirm(None, self.sample)
        self.assertFalse(ok)
        for change in ({}, {"sequence": 2}, {"at": time.time()},
                       {"sequence": 2, "at": time.time(), "pid": 13},
                       {"sequence": 2, "at": time.time(), "worker_epoch": "next"},
                       {"status": "unknown"}, {"status": "alive"}, {"status": "blocked"}):
            self.assertFalse(r.confirm(first, dict(self.sample, **change))[1])
        self.assertTrue(r.confirm(first, dict(self.sample, sequence=2, at=time.time()))[1])

    def test_budget(self):
        for stamps in ([99], [-400, 90], [-900, -800, -700]):
            with self.assertRaises(r.Blocked):
                r.budget(stamps, 100)
        self.assertEqual([-500], r.budget([-4000, -500], 100))

    def test_idle(self):
        for table, value in (("scheduler_draining_workers", 8182), ("scheduler_jobs", "waiting"),
                             ("scheduler_cloud_calls", "submission_unknown"), ("scheduler_cloud_calls", None),
                             ("scheduler_api_recovery", "pending"), ("scheduler_cloud_tasks", "uploading"),
                             ("agent_tasks", "running"), ("pending_history", 1)):
            self.db.execute(f"INSERT INTO {table} VALUES(?)", (value,))
            with self.assertRaises(r.Blocked):
                r.idle(self.db, self.root, self.identity, "old")
            self.db.execute(f"DELETE FROM {table}")
        self.assertTrue(r.idle(self.db, self.root, self.identity, "old"))
        with self.assertRaises(r.Blocked):
            r.idle(self.db, self.root, self.identity, "other")

    def test_simulation_dedup_and_peers(self):
        with patch.object(self.c, "sample", return_value=self.sample), patch.object(self.c, "target"):
            self.c.tick()
            self.sample.update(sequence=2, at=time.time()-2)
            self.c.tick()
            self.assertEqual("peer_unhealthy", self.c.state["8182"]["event"][1])
            with patch.object(self.c, "peers"):
                for i in (3, 4):
                    self.sample.update(sequence=i, at=time.time())
                    self.c.tick()
                self.assertEqual("would_restart", self.c.state["8182"]["event"][0])
                self.assertEqual(3, ops.record.call_count)
                self.assertNotIn("attempts", json.loads(self.c.path.read_text())["8182"])

    def test_multiple_dead(self):
        self.args.ports.append(8183)
        with patch.object(self.c, "sample", return_value=self.sample), patch.object(self.c, "act") as act:
            self.c.tick()
            self.sample.update(sequence=2, at=time.time())
            self.c.tick()
            act.assert_not_called()
            self.assertEqual("multiple_failures", self.c.state["8182"]["event"][1])
