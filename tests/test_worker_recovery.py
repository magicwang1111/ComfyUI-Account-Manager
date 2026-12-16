import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import os
import subprocess
import sys

from tools import resource_ops as ops
from tools import worker_recovery as r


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
            CREATE TABLE scheduler_cloud_tasks(cloud_status,manifest_upload_status,artifact_count,completed_at);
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
                             ("scheduler_api_recovery", "pending"),
                             ("agent_tasks", "running"), ("pending_history", 1)):
            self.db.execute(f"INSERT INTO {table} VALUES(?)", (value,))
            with self.assertRaises(r.Blocked):
                r.idle(self.db, self.root, self.identity, "old")
            self.db.execute(f"DELETE FROM {table}")
        self.assertTrue(r.idle(self.db, self.root, self.identity, "old"))
        with self.assertRaises(r.Blocked):
            r.idle(self.db, self.root, self.identity, "other")

    def test_archive_requires_settled_manifest_even_when_empty(self):
        for values in (("uploading", "uploaded", 1, 100), ("no_artifacts", "pending", 0, None),
                       ("no_artifacts", "uploaded", 1, 100), ("no_artifacts", "uploaded", 0, None),
                       ("no_artifacts", None, 0, 100), ("cloud_failed", "uploading", 1, None)):
            self.db.execute("INSERT INTO scheduler_cloud_tasks VALUES(?,?,?,?)", values)
            with self.assertRaisesRegex(r.Blocked, "cloud_upload"):
                r.idle(self.db, self.root, self.identity, "old")
            self.db.execute("DELETE FROM scheduler_cloud_tasks")
        self.db.execute("INSERT INTO scheduler_cloud_tasks VALUES('no_artifacts','uploaded',0,100)")
        self.assertTrue(r.idle(self.db, self.root, self.identity, "old"))

    def test_missing_signal_support_never_consumes_budget(self):
        with patch.object(r.signal, "pidfd_send_signal", None, create=True):
            with self.assertRaisesRegex(r.Blocked, "pidfd_unavailable"):
                self.c.stop(self.identity, "test", [])
        self.assertFalse(self.c.path.exists())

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

    def test_verify_replacement(self):
        self.c.probe = ops.load("test_probe", ops.ROOT / "utils/recovery_probe.py")
        self.c.deadline = time.monotonic() + 10
        self.c.state["8182"] = {}
        self.db.execute("UPDATE scheduler_workers SET pid=13,worker_epoch='new'")
        new = dict(self.sample, pid=13, worker_epoch="new", status="alive")
        updates = []

        def beat(_):
            self.db.execute("UPDATE scheduler_workers SET last_heartbeat=?", (time.time(),))
            updates.append(1)
            if len(updates) == 3:
                self.assertEqual("requested", self.db.execute("SELECT state FROM scheduler_worker_probes").fetchone()[0])
                self.db.execute("UPDATE scheduler_worker_probes SET state='succeeded'")

        with patch.object(self.c, "sample", return_value=new), patch.object(self.c, "peers"), patch.object(
                r.time, "sleep", side_effect=beat):
            self.c.verify(self.identity)
        self.assertEqual(3, len(updates))
        self.assertIsNone(self.db.execute("SELECT quarantine_reason FROM scheduler_workers").fetchone()[0])

    def test_reused_generation_and_timeout(self):
        self.c.deadline = time.monotonic() + 10
        with patch.object(self.c, "sample", return_value=self.sample), patch.object(r.time, "sleep"):
            with self.assertRaisesRegex(r.Blocked, "unexpected_replacement"):
                self.c.verify(self.identity)
        self.c.deadline = time.monotonic()
        with self.assertRaisesRegex(r.Blocked, "verification_timeout"):
            self.c.verify(self.identity)
        self.assertEqual("dead", self.db.execute("SELECT quarantine_reason FROM scheduler_workers").fetchone()[0])

    def test_start_only_after_exit(self):
        manager = Path("/mnt/Comfyui-admin/manage_comfyui.sh")
        self.args.manager = manager
        self.args.dry_run = False
        self.c.state["8182"] = {}
        with patch.dict(os.environ, AM_WORKER_RECOVERY="1", AM_WORKER_RECOVERY_PORTS="8182",
                        AM_WORKER_RECOVERY_APPROVED_BY="test"), patch.object(self.c, "stop"), patch.object(
                self.c, "peers"), patch.object(self.c, "verify"), patch.object(r.subprocess, "run") as run, patch.object(
                type(manager), "resolve", autospec=True, side_effect=lambda p, **kw: p):
            with self.assertRaisesRegex(r.Blocked, "port_occupied"):
                self.c.act(self.identity, "12:34", [])
            run.assert_not_called()
            ops.metrics.process_ids.return_value = {}
            run.return_value.returncode = 0
            with patch.object(ops, "port_open", return_value=False), patch.object(self.c, "available", return_value=True):
                self.c.act(self.identity, "12:34", [])
            run.assert_called_once_with(["bash", str(manager), "start", "8182"], timeout=45, check=False)

    def test_pidfd_only_stops_owned_dummy(self):
        if not hasattr(os, "pidfd_open"):
            # Some Linux builds omit pidfd_open. Verify refusal locally and
            # require the real process test under a capable system interpreter.
            with self.assertRaisesRegex(r.Blocked, "pidfd_unavailable"):
                self.c.stop(self.identity, "test", [])
            self.assertFalse(self.c.path.exists())
            if sys.platform == "linux":
                interpreter = Path("/usr/bin/python3")
                self.assertFalse(interpreter.samefile(sys.executable), "system Python lacks pidfd_open")
                subprocess.run([str(interpreter), "-B", "-m", "unittest", self.id()],
                               cwd=ops.ROOT, check=True, timeout=45)
            return
        self.args.root = self.root / "custom_nodes" / "plugin"
        self.args.root.mkdir(parents=True)
        (self.root / "main.py").write_text("import time; time.sleep(30)")
        with subprocess.Popen([sys.executable, "main.py", "--port", "8182"], cwd=self.root) as child:
            try:
                self.db.execute("UPDATE scheduler_workers SET pid=?", (child.pid,))
                self.c.state["8182"] = {}
                with patch.object(self.c, "target"), patch.object(r, "idle"):
                    with self.assertRaisesRegex(r.Blocked, "unexpected_process"):
                        self.c.stop((8181, child.pid, "old"), "test", [])
                    self.assertIsNone(child.poll())
                    self.c.stop((8182, child.pid, "old"), "test", [])
                    self.assertEqual(-15, child.wait(timeout=3))
                    self.assertEqual(1, len(r.read(self.c.path)["8182"]["attempts"]))
            finally:
                if child.poll() is None:
                    child.terminate()

    def test_multiple_dead(self):
        self.args.ports.append(8183)
        with patch.object(self.c, "sample", return_value=self.sample), patch.object(self.c, "act") as act:
            self.c.tick()
            self.sample.update(sequence=2, at=time.time())
            self.c.tick()
            act.assert_not_called()
            self.assertEqual("multiple_failures", self.c.state["8182"]["event"][1])
