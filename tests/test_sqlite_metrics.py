import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from .resource_test_support import module

metrics = module('utils.sqlite_metrics', 'utils/sqlite_metrics.py')
scheduler = module('utils.scheduler_store', 'utils/scheduler_store.py')


class SqliteMetricsTests(unittest.TestCase):
    def test_locked_writer_and_success_are_distinct(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, AM_SQLITE_METRICS="1"):
            store = scheduler.SchedulerStore(Path(root) / 'jobs.db')
            with closing(store._connect()) as db, closing(store._connect()) as writer:
                writer.execute("BEGIN IMMEDIATE")
                db.execute("PRAGMA busy_timeout=10")
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("BEGIN IMMEDIATE")
                writer.execute("ROLLBACK")
            store.enqueue((0, "private-id", {}, {}, [], {}), "alice", 8180)
            store.claim(8180, 123)
            store.heartbeat(8180, 123, 60)
            report = metrics.snapshot()
            self.assertNotIn("private-id", json.dumps(report))
            self.assertTrue(any(r["failures"] for r in report.values()))
            for name in ("heartbeat", "claim", "enqueue"):
                row = report["scheduler_store." + name]
                for phase in ("wait_ms", "hold_ms", "commit_ms", "writer_ms"):
                    self.assertGreaterEqual(row[phase]["p99"], 0)
                self.assertIsNotNone(row["last_success"])

    def test_writer_time_excludes_wait_and_includes_commit(self):
        with patch.object(metrics, '_stats', {}):
            metrics._record('sample', 5, .02, .08, None)
            metrics._record('sample', 2, None, None, 'SQLITE_BUSY')
            row = metrics.snapshot()['sample']
            self.assertEqual(row['writer_ms']['n'], 1)
            self.assertEqual(row['writer_ms']['maximum'], 100)

    def test_active_holder_and_slow_log_exclude_parameters(self):
        with tempfile.TemporaryDirectory() as root, patch.object(metrics, 'SLOW_SECONDS', 0), \
                patch.object(metrics, '_port', 8182):
            with self.assertLogs(metrics.__name__, 'WARNING') as output:
                with closing(sqlite3.connect(Path(root)/'tmp.db', factory=metrics.TimedConnection,
                                             isolation_level=None)) as db:
                    db.execute('CREATE TABLE sample(value)')
                    db.execute('BEGIN IMMEDIATE')
                    db.execute('INSERT INTO sample VALUES(?)', ('never-log-this',))
                    self.assertTrue(any(r['phase'] == 'holding' for r in metrics.active_writers()))
                    db.execute('COMMIT')
                    db.execute('UPDATE sample SET value=?', ('never-log-this',))
                    db.execute('BEGIN IMMEDIATE')
                self.assertEqual([], metrics.active_writers())
            text = str(output.output)
            self.assertNotIn('never-log-this', text)
            for value in ('port=8182', f'pid={os.getpid()}', 'hold_ms=', 'wait_ms=', 'result=rollback',
                          'phase=statement', 'test_active_holder'):
                self.assertIn(value, text)
