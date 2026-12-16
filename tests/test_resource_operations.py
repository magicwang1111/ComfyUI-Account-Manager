"""Safety regression tests for isolated maintenance; never starts real instances."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from .resource_test_support import ops


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.database=self.root/'scheduler.sqlite3'
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executescript('''
              CREATE TABLE scheduler_jobs(status TEXT,worker_port INTEGER);
              CREATE TABLE scheduler_cloud_calls(state TEXT);
              CREATE TABLE scheduler_draining_workers(port INTEGER PRIMARY KEY);
              CREATE TABLE scheduler_workers(port INTEGER PRIMARY KEY,pid INTEGER,last_heartbeat REAL);
            ''')
        self.args=argparse.Namespace(root=self.root,manager=self.root/'manager.sh',monitor_dir=self.root,
            state_dir=self.root,report=self.root/'report.jsonl',ports=[8180,8181],dry_run=False,
            approved_by='test-policy',startup_seconds=1,stabilise_seconds=0,nofile=8192,
            failures=3,max_attempts=3,backoff=300)

    def test_failed_start_stops_later_instances_and_restores_drain(self):
        snapshot={'pid':123,'lifecycle':'123:1','at':time.time(),'counts':{'running':0,'queued':0,'video_request_tasks':0,'audio_request_tasks':0}}
        fake_time=types.SimpleNamespace(now=lambda zone:types.SimpleNamespace(hour=0))
        with patch.object(ops,'datetime',fake_time), patch.object(ops,'snapshot',return_value=snapshot), \
             patch.object(ops.metrics,'process_ids',return_value={8180:[123],8181:[123]}), \
             patch.object(ops.metrics,'sample_process',return_value={'lifecycle':'123:1'}), \
             patch.object(ops.rolling,'check_pressure'),patch.object(ops.rolling,'check_others'), \
             patch.object(ops.rolling,'run_preflight'),patch.object(ops.rolling,'stop_idle',return_value=True), \
             patch.object(ops.subprocess,'run',side_effect=RuntimeError('startup failed')) as start:
            with self.assertRaises(SystemExit):ops.daily(self.args)
        self.assertEqual(start.call_count,1)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM scheduler_draining_workers').fetchone()[0],0)

    def test_loop_delay_and_fresh_evidence_only(self):
        pulse = ops.storage.LoopPulse()
        loop = types.SimpleNamespace(call_later=lambda *args: None)
        self.assertEqual({}, pulse.snapshot())
        with patch.object(time, "monotonic", side_effect=[10, 16, 16, 17, 80]):
            pulse.beat(loop)
            self.assertEqual(6000, pulse.snapshot()["loop_age_ms"])
            pulse.beat(loop)
            self.assertEqual(5000, pulse.snapshot()["recent_loop_delay_ms"])
            self.assertNotIn("recent_loop_delay_ms", pulse.snapshot())
        path = self.root / "worker-8180.json"
        path.write_text(json.dumps(dict(at=time.time(), loop_age_ms=6000, payload="secret")))
        with patch.object(ops.metrics, "process_ids", return_value={8180: [123]}), patch.object(
                ops.storage, "validate_worker", side_effect=[("unknown", None), ("alive", "a"*32)]):
            self.assertEqual({}, ops.failure_evidence(self.args, 8180))
            evidence = ops.failure_evidence(self.args, 8180)
            self.assertEqual(6000, evidence["loop_age_ms"])
            self.assertNotIn("payload", evidence)

    def test_busy_daily_never_stops_or_starts(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO scheduler_jobs VALUES ('queued',8180)")
        with patch.object(ops,'datetime',types.SimpleNamespace(now=lambda zone:types.SimpleNamespace(hour=0))), \
             patch.object(ops.rolling,'stop_idle') as stop,patch.object(ops.subprocess,'run') as run:
            ops.daily(self.args)
        stop.assert_not_called();run.assert_not_called()

    def test_idle_instances_restart_sequentially_and_verify_limits(self):
        row={'pid':123,'lifecycle':'123:1','at':time.time(),'counts':{'running':0,'queued':0,'video_request_tasks':0,'audio_request_tasks':0}}
        identities=[{8180:[123]},{8180:[124]},{8181:[123]},{8181:[125]}]
        def resource(pid,port):return {'lifecycle':f'{pid}:1','fd_soft':8192,'fd_hard':1048576}
        with patch.object(ops,'datetime',types.SimpleNamespace(now=lambda zone:types.SimpleNamespace(hour=0))), \
             patch.object(ops,'snapshot',return_value=row),patch.object(ops.metrics,'process_ids',side_effect=identities), \
             patch.object(ops.metrics,'sample_process',side_effect=resource),patch.object(ops.rolling,'check_pressure'), \
             patch.object(ops.rolling,'check_others'),patch.object(ops.rolling,'run_preflight') as preflight, \
             patch.object(ops.rolling,'stop_idle',return_value=True),patch.object(ops.rolling,'ready',return_value=True), \
             patch.object(ops.rolling,'stabilise'),patch.object(ops.subprocess,'run') as start:
            ops.daily(self.args)
        self.assertEqual([c.args[0][-1] for c in start.call_args_list],['8180','8181'])
        self.assertEqual(preflight.call_count,1)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM scheduler_draining_workers').fetchone()[0],0)

    def test_dry_run_keeps_database_identical(self):
        before=self.database.read_bytes();self.args.dry_run=True
        with patch.object(ops,'datetime',types.SimpleNamespace(now=lambda zone:types.SimpleNamespace(hour=0))):
            ops.daily(self.args)
        self.assertEqual(self.database.read_bytes(),before)

    def test_start_retries_after_old_tmux_pane_exits_without_python(self):
        self.args.ports=[8180]
        row={'pid':123,'lifecycle':'123:1'}
        def resource(pid,port):return {'lifecycle':f'{pid}:1','fd_soft':8192,'fd_hard':1048576}
        with patch.object(ops,'datetime',types.SimpleNamespace(now=lambda zone:types.SimpleNamespace(hour=0))), \
             patch.object(ops,'snapshot',return_value=row),patch.object(ops.metrics,'process_ids',side_effect=[{8180:[123]},{},{8180:[124]}]), \
             patch.object(ops.metrics,'sample_process',side_effect=resource),patch.object(ops.rolling,'check_pressure'), \
             patch.object(ops.rolling,'check_others'),patch.object(ops.rolling,'run_preflight'), \
             patch.object(ops.rolling,'stop_idle',return_value=True),patch.object(ops.rolling,'ready',return_value=True), \
             patch.object(ops.rolling,'stabilise'),patch.object(ops,'port_open',return_value=False), \
             patch.object(ops.time,'sleep'),patch.object(ops.subprocess,'run') as start:
            ops.daily(self.args)
        self.assertEqual(start.call_count,2)
        self.assertTrue(all(c.args[0][-2:]==['start','8180'] for c in start.call_args_list))

    def test_watchdog_repeated_failures_use_start_and_persist_attempt(self):
        self.args.ports=[8180]
        with patch.object(ops.metrics,'process_ids',return_value={}),patch.object(ops,'port_open',return_value=False), \
             patch.object(ops.rolling,'http_health',return_value=(False,'exited')), \
             patch.object(ops.subprocess,'run',return_value=types.SimpleNamespace(returncode=0)) as start:
            for _ in range(4):ops.watchdog(self.args)
        self.assertEqual(start.call_count,1)
        self.assertEqual(start.call_args.args[0][-2:],['start','8180'])
        state=json.loads((self.root/'watchdog.json').read_text())
        self.assertEqual(len(state['8180']['attempts']),1)

    def test_thread_evidence_requires_matching_fresh_lifecycle(self):
        process = self.root / '123'
        process.mkdir()
        (process / 'stat').write_text('123 (worker) ' + '0 ' * 19 + '42')
        path = self.root / 'worker-8180.json'
        sample = dict(schema_version=1, port=8180, pid=123, lifecycle='123:42', at=100,
                      worker_epoch='a' * 32, thread='dead')
        for changes, expected in [({}, 'dead'), ({'at': 80}, 'unknown'),
                                  ({'lifecycle': '123:41'}, 'unknown'), ({'pid': 124}, 'unknown'),
                                  ({'thread': 'alive', 'phase': 'blocked'}, 'blocked'),
                                  ({'thread': 'unobserved', 'started_at': 99}, 'starting')]:
            path.write_text(json.dumps(dict(sample, **changes)))
            self.assertEqual(ops.worker_evidence(path, 8180, 123, 100, self.root)[0], expected)

    def test_dead_worker_reported_once_even_when_http_and_heartbeat_pass(self):
        self.args.ports = [8180]
        (self.root / 'worker-8180.json').write_text('{}')
        with patch.dict(ops.os.environ, AM_WORKER_OBSERVE='1'), \
             patch.object(ops.metrics, 'process_ids', return_value={8180: [123]}), \
             patch.object(ops.rolling, 'http_health', return_value=(True, '401')), \
             patch.object(ops.rolling, 'heartbeat_fresh', return_value=True), \
             patch.object(ops, 'port_open', return_value=True), \
             patch.object(ops, 'worker_evidence', return_value=('dead', 'a' * 32)), \
             patch.object(ops.subprocess, 'run') as command:
            ops.watchdog(self.args)
            ops.watchdog(self.args)
            command.assert_not_called()
        event = json.loads(self.args.report.read_text())
        self.assertEqual(event['thread'], 'dead')
        self.assertTrue(event['would_isolate'])

    def test_quarantine_blocks_daily_rolling_and_exit_recovery(self):
        self.args.ports = [8180]
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("ALTER TABLE scheduler_workers ADD COLUMN quarantine_reason TEXT")
            db.execute("INSERT INTO scheduler_workers VALUES(8180,123,?,'dead')", (time.time(),))
        self.assertEqual(ops.safe_database(self.database, 8180), (False, 'worker_quarantined'))
        self.assertFalse(ops.rolling.heartbeat_fresh(self.database, 8180))
        self.assertFalse(ops.rolling.stop_idle(self.database, 8180))
        with patch.object(ops.metrics, 'process_ids', return_value={}), patch.object(
                ops, 'port_open', return_value=False), patch.object(
                ops.rolling, 'http_health', return_value=(False, 'exited')), patch.object(
                ops.subprocess, 'run') as command:
            for _ in range(4):
                ops.watchdog(self.args)
            command.assert_not_called()
        self.assertIn('worker_quarantine_skip', self.args.report.read_text())

    def test_watchdog_respects_operator_pause(self):
        self.args.ports=[8180];self.args.failures=1
        with closing(sqlite3.connect(self.database)) as db, db:db.execute('INSERT INTO scheduler_draining_workers VALUES (8180)')
        with patch.object(ops.metrics,'process_ids',return_value={}),patch.object(ops,'port_open',return_value=False), \
             patch.object(ops.rolling,'http_health',return_value=(False,'exited')),patch.object(ops.subprocess,'run') as start:
            ops.watchdog(self.args)
        start.assert_not_called()


if __name__=='__main__':unittest.main()
