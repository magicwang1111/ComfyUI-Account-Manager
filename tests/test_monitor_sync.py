"""All sources in these tests are disposable synthetic databases."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from monitor.diagnostics import diagnose
from monitor.reports import Reports
from monitor.source import Source
from monitor.store import Store, SyncEngine


def test_idle_readonly_keeper_retains_wal_without_blocking_checkpoint(tmp_path):
    path = tmp_path / 'source.sqlite3'
    source = Source(path)
    writer = sqlite3.connect(path)
    try:
        writer.execute('PRAGMA journal_mode=WAL')
        writer.execute('CREATE TABLE sample(value INTEGER)')
        writer.commit()
        source.keep_open()
        assert not source._keeper.in_transaction
        assert source._keeper.execute('PRAGMA query_only').fetchone()[0] == 1
        writer.close()
        assert Path(str(path) + '-wal').exists()
        writer = sqlite3.connect(path, timeout=.1)
        writer.execute('INSERT INTO sample VALUES(1)')
        writer.commit()
        assert writer.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone() == (0, 0, 0)
        with closing(source.connect()) as reader:
            assert reader.execute('SELECT COUNT(*) FROM sample').fetchone()[0] == 1
        previous = source._keeper
        source.keep_open()
        assert source._keeper is previous
        source.close()
        assert source._keeper is None
        source.keep_open()
        assert source._keeper is not previous
    finally:
        source.close()
        writer.close()


def test_monitor_wal_settings_are_connection_local(tmp_path):
    from monitor.sampling import ResourceHistory
    store = Store(tmp_path / 'monitor.db')
    history = ResourceHistory(store.path)
    source = Source(tmp_path / 'scheduler.db')
    make_source(source.path)
    with closing(sqlite3.connect(source.path)) as raw:
        original = raw.execute('PRAGMA synchronous').fetchone()[0]
    for connect in (store.connect, history._connect):
        with closing(connect()) as db:
            assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
            assert db.execute('PRAGMA synchronous').fetchone()[0] == 1
            assert db.execute('PRAGMA wal_autocheckpoint').fetchone()[0] == 64
    with closing(source.connect()) as db:
        assert db.execute('PRAGMA query_only').fetchone()[0] == 1
        assert db.execute('PRAGMA synchronous').fetchone()[0] == original


def test_monitor_keeper_keeps_wal_without_pinning_pages(tmp_path):
    store = Store(tmp_path / 'monitor.db')
    wal = Path(str(store.path) + '-wal')
    store.keep_open()
    try:
        assert not store._keeper.in_transaction
        with closing(store.connect()) as db, db:
            store.put_state(db, {'last_success_at': 20})
        assert wal.stat().st_size > 0
        with closing(store.connect()) as db:
            assert tuple(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()) == (0, 0, 0)
            assert store.read_state(db)['last_success_at'] == 20
    finally:
        store.close()
    assert not wal.exists()


def make_source(path, wal=True):
    with closing(sqlite3.connect(path)) as db:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE scheduler_jobs(
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,prompt_id TEXT NOT NULL UNIQUE,
                owner_id TEXT NOT NULL,client_id TEXT,ingress_port INTEGER,worker_port INTEGER,
                priority REAL NOT NULL DEFAULT 0,payload TEXT NOT NULL DEFAULT '{}',status TEXT NOT NULL,
                concurrency_limit INTEGER NOT NULL DEFAULT 6,submitted_at REAL NOT NULL,
                started_at REAL,finished_at REAL,heartbeat_at REAL,error TEXT,wait_round INTEGER DEFAULT 0,disk_wait TEXT
            );
            CREATE INDEX scheduler_jobs_status_priority ON scheduler_jobs(status,priority,sequence);
            CREATE INDEX scheduler_jobs_owner_status ON scheduler_jobs(owner_id,status);
            CREATE TABLE scheduler_workers(port INTEGER PRIMARY KEY,pid INTEGER NOT NULL,active_prompt_id TEXT,last_heartbeat REAL NOT NULL);
            CREATE TABLE scheduler_draining_workers(port INTEGER PRIMARY KEY);
            CREATE TABLE scheduler_cloud_calls(prompt_id TEXT,owner_id TEXT,node_id TEXT,provider TEXT,state TEXT,provider_state TEXT,
                request_body TEXT,error TEXT);
            CREATE INDEX cloud_prompt ON scheduler_cloud_calls(prompt_id);
        """)
        db.executemany("INSERT INTO scheduler_workers VALUES(?,?,NULL,?)", [(8180 + i, 70000 + i, 1000) for i in range(8)])
        db.commit()


def insert_job(path, prompt_id, owner_id="A", status="completed", submitted_at=100, started_at=110, finished_at=130, **extra):
    row = {"prompt_id": prompt_id, "owner_id": owner_id, "status": status, "submitted_at": submitted_at,
           "started_at": started_at, "finished_at": finished_at, "ingress_port": 8180, "worker_port": 8181, **extra}
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"INSERT INTO scheduler_jobs({','.join(row)}) VALUES({','.join('?' for _ in row)})", list(row.values()))
        db.commit()


class MonitorSyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source_path = self.root / "scheduler.sqlite3"
        make_source(self.source_path)
        self.source = Source(self.source_path)
        self.store = Store(self.root / "monitor.sqlite3")
        self.engine = SyncEngine(self.source, self.store, batch_size=2, reconcile_seconds=0)
        self.reports = Reports(self.store)

    def execute(self, sql, args=()):
        with closing(sqlite3.connect(self.source_path)) as db:
            db.execute(sql, args)
            db.commit()

    def test_readonly_source_does_not_create_missing_files_or_change_schema(self):
        with closing(self.source.connect()) as db:
            before = db.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("CREATE TABLE forbidden(id)")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM scheduler_workers")
        self.source.snapshot()
        self.engine.tick()
        with closing(self.source.connect()) as db:
            after = db.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
        self.assertEqual(before, after)
        missing = self.root / "does-not-exist.sqlite3"
        with self.assertRaises(sqlite3.OperationalError):
            Source(missing).snapshot()
        self.assertFalse(missing.exists())
        with self.assertRaises(ValueError):
            Store(self.source_path)

    def test_backfill_new_work_and_resume_do_not_duplicate_or_block_each_other(self):
        for i in range(8):
            insert_job(self.source_path, f"old-{i}")
        insert_job(self.source_path, "active", status="waiting", finished_at=None, worker_port=None, wait_round=2)
        self.engine.tick(now=1000)
        self.assertFalse(self.store.sync_status()["backfill_complete"])
        self.assertIsNotNone(self.reports.job("old-7", {}))
        insert_job(self.source_path, "new-finished", submitted_at=1001, started_at=1002, finished_at=1003)
        self.execute("UPDATE scheduler_jobs SET status='running',worker_port=8185 WHERE prompt_id='active'")
        self.engine.tick(now=1005)
        self.assertIsNotNone(self.reports.job("new-finished", {}))
        self.assertEqual(8185, self.reports.job("active", {})["worker_port"])
        self.execute("UPDATE scheduler_jobs SET status='completed',finished_at=1010 WHERE prompt_id='active'")
        # New engine loads committed cursors after an interrupted import.
        engine = SyncEngine(self.source, self.store, batch_size=2, reconcile_seconds=0)
        for i in range(12):
            engine.tick(now=1010 + i)
        self.assertTrue(self.store.sync_status()["backfill_complete"])
        self.assertEqual(10, self.reports.jobs({}, {})["total"])
        active = self.reports.job("active", {})
        self.assertEqual("completed", active["status"])
        self.assertEqual(2, active["wait_round"])
        self.assertEqual(10, active["queue_seconds"])

    def test_late_success_clears_diagnosis_and_all_reports_use_corrected_result(self):
        insert_job(self.source_path, "lost", status="worker_lost")
        self.engine.tick(now=1000)
        self.assertEqual(1, self.reports.jobs({"status": "abnormal"}, {})["total"])
        self.execute("UPDATE scheduler_jobs SET status='completed',finished_at=999,error=? WHERE prompt_id='lost'", ("API_KEY=do-not-copy",))
        self.engine.tick(now=1005)
        row = self.reports.job("lost", {})
        self.assertIsNone(row["reason_code"])
        self.assertEqual("执行完成", row["summary"])
        self.assertEqual(0, self.reports.jobs({"status": "abnormal"}, {})["total"])
        user = self.reports.users({}, {})["items"][0]
        self.assertEqual(1, user["completed"])
        self.assertIsNone(user["last_abnormal"])
        self.assertEqual("completed", user["last_job"]["status"])

    def test_reconcile_skips_unchanged_rows_but_detects_corrections(self):
        insert_job(self.source_path, 'done')
        insert_job(self.source_path, 'old', status='worker_lost')
        self.engine.tick(now=1700000000)
        with closing(self.store.connect()) as db:
            db.executescript("""
                CREATE TABLE changes(id TEXT);
                CREATE TRIGGER changed AFTER UPDATE ON jobs BEGIN
                    INSERT INTO changes VALUES(new.prompt_id);
                END;
            """)
        self.assertTrue(self.engine.tick(now=1700000005)['ok'])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM changes').fetchone()[0], 0)
        self.execute("UPDATE scheduler_jobs SET worker_port=8187 WHERE prompt_id='done'")
        for i in range(2):
            self.assertTrue(self.engine.tick(now=1700000010+i)['ok'])
        self.assertEqual(self.reports.job('done', {})['worker_port'], 8187)
        with closing(self.store.connect()) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT id FROM changes')], ['done'])

    def test_due_lost_retry_only_updates_rotation_time(self):
        insert_job(self.source_path, 'lost', status='worker_lost', finished_at=999)
        self.engine.tick(now=1000)
        with closing(self.store.connect()) as db:
            db.executescript("""CREATE TRIGGER no_rewrite BEFORE UPDATE OF status ON jobs BEGIN
                SELECT RAISE(ABORT,'unnecessary full update'); END;""")
        self.assertTrue(self.engine.tick(now=1005)['ok'])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute('SELECT last_checked_at FROM jobs').fetchone()[0], 1005)

    def test_reject_same_monitor_and_source_before_sync(self):
        with self.assertRaisesRegex(ValueError, 'must differ'):
            SyncEngine(Source(self.store.path), self.store, tick_seconds=5)

    def test_spread_reconciliation_preserves_budget_and_cursor(self):
        engine = SyncEngine(self.source, self.store, batch_size=50, tick_seconds=5)
        state = {}
        for size in (50, 2):
            engine.batch_size = size
            limits = []
            for i in range(12):
                now = 1700000000 + size * 60 + i * 5
                limits.append(engine.reconcile_limit(state, now))
                self.assertEqual(engine.reconcile_limit(state, now + .1), 0)
            self.assertEqual(sum(limits), size)
            self.assertLessEqual(max(limits) - min(limits), 1)
        for i in range(8):
            insert_job(self.source_path, str(i))
        engine = SyncEngine(self.source, self.store, batch_size=8, tick_seconds=15)
        engine.tick(now=1000)
        for i in range(1, 5):
            engine = SyncEngine(self.source, self.store, batch_size=8, tick_seconds=15)
            self.assertTrue(engine.tick(now=1000 + 15*i)['ok'])
            with closing(self.store.connect()) as db:
                self.assertEqual(self.store.read_state(db)['reconcile_after'], i*2)

    def test_lost_retry_age_and_restart(self):
        now = 1700000000
        delays = [(60, 5), (600, 30), (3600, 300), (86400, 1800), (604800, 7200), (2592000, 86400)]
        for age, delay in delays:
            insert_job(self.source_path, str(delay), status='worker_lost', finished_at=now-age)
        engine = SyncEngine(self.source, self.store, reconcile_seconds=999999)
        self.assertTrue(engine.tick(now)['ok'])
        self.execute("UPDATE scheduler_jobs SET status='completed'")
        engine = SyncEngine(self.source, self.store, reconcile_seconds=999999)
        for _, delay in delays:
            self.assertTrue(engine.tick(now + delay - 1)['ok'])
            self.assertEqual(self.reports.job(str(delay), {})['status'], 'worker_lost')
            self.assertTrue(engine.tick(now + delay)['ok'])
            self.assertEqual(self.reports.job(str(delay), {})['status'], 'completed')

    def test_periodic_reconcile_catches_old_correction_and_source_cleanup(self):
        for i in range(6):
            insert_job(self.source_path, f"old-{i}")
        for i in range(4):
            self.engine.tick(now=1000 + i)
        self.execute("UPDATE scheduler_jobs SET status='failed' WHERE prompt_id='old-0'")
        self.execute("DELETE FROM scheduler_jobs WHERE prompt_id='old-1'")
        for i in range(8):
            self.engine.tick(now=1100 + i)
        self.assertEqual("failed", self.reports.job("old-0", {})["status"])
        missing = self.reports.job("old-1", {})
        self.assertTrue(missing["source_missing"])
        self.assertEqual("completed", missing["status"])
        self.assertIsNotNone(self.store.sync_status()["last_full_reconcile_at"])

    def test_source_replacement_and_sequence_rollback_pause_merge(self):
        insert_job(self.source_path, "first")
        self.engine.tick(now=1000)
        replacement = self.root / "replacement.sqlite3"
        make_source(replacement)
        insert_job(replacement, "other")
        os.replace(replacement, self.source_path)
        result = self.engine.tick(now=1005)
        self.assertEqual("source_changed", result["error_code"])
        self.assertIsNone(self.reports.job("other", {}))
        self.assertEqual(1000, self.store.sync_status()["last_success_at"])

    def test_failed_target_transaction_does_not_advance_cursor(self):
        for i in range(5):
            insert_job(self.source_path, f"job-{i}")
        self.engine.tick(now=1000)
        with closing(self.store.connect()) as db:
            old_state = self.store.read_state(db)
        original = self.store.upsert

        def interrupted(db, rows, now):
            original(db, rows, now)
            raise sqlite3.OperationalError("synthetic interrupted commit")

        with patch.object(self.store, "upsert", interrupted):
            self.assertFalse(self.engine.tick(now=1005)["ok"])
        with closing(self.store.connect()) as db:
            state = self.store.read_state(db)
        self.assertEqual(old_state["backfill_before"], state["backfill_before"])
        self.assertEqual(2, self.reports.jobs({}, {})["total"])
        for i in range(5):
            self.engine.tick(now=1010 + i)
        self.assertEqual(5, self.reports.jobs({}, {})["total"])

    def test_snapshot_is_shared_counts_and_optional_draining_is_not_created(self):
        insert_job(self.source_path, "waiting", status="waiting", finished_at=None, worker_port=None)
        insert_job(self.source_path, "running", status="running", finished_at=None)
        self.execute("INSERT INTO scheduler_draining_workers VALUES(8187)")
        snapshot = self.source.snapshot()
        self.assertEqual(8, len(snapshot["workers"]))
        self.assertEqual(1, snapshot["counts"]["waiting"])
        self.assertEqual([8187], snapshot["draining"])
        self.assertNotIn("payload", snapshot["jobs"][0])
        self.assertNotIn("error", snapshot["jobs"][0])
        self.execute("DROP TABLE scheduler_draining_workers")
        self.assertEqual([], self.source.snapshot()["draining"])
        with closing(self.source.connect()) as db:
            self.assertNotIn("scheduler_draining_workers", {r[0] for r in db.execute("SELECT name FROM sqlite_master")})

    def test_cloud_evidence_double_matches_owner_and_is_redacted(self):
        self.execute("INSERT INTO scheduler_cloud_calls VALUES(?,?,?,?,?,?,?,?)",
                     ("p", "A", "35", "seedance_ark", "submission_unknown", "running", "secret-body", "secret-error"))
        self.assertEqual([], self.source.cloud_calls("p", "B"))
        row = self.source.cloud_calls("p", "A")[0]
        self.assertEqual("seedance_ark", row["provider"])
        self.assertIn("避免重复", row["suggestion"])
        self.assertNotIn("secret", json.dumps(row))

    def test_diagnostics_never_persist_raw_secrets_and_success_ignores_error(self):
        message = repr(("execution_error", {"node_id": "35", "node_type": "Wan 3.0 API Text To Video",
            "exception_type": "RateLimitError", "status_code": 429,
            "exception_message": "HTTP 429 token=secret-key prompt=private-text C:\\secret\\file.png <script>alert(1)</script>",
            "current_inputs": {"secret": "private-input"}, "traceback": ["secret-trace"]}))
        insert_job(self.source_path, "failure", status="failed", error=message)
        insert_job(self.source_path, "success", error=message)
        self.engine.tick(now=1000)
        failure = self.reports.job("failure", {})
        self.assertEqual("api_rate_limit", failure["reason_code"])
        self.assertEqual("35", failure["node_id"])
        self.assertEqual("429", failure["error_code"])
        self.assertEqual("Wan 3.0 API Text To Video", failure["node_type"])
        self.assertIsNone(self.reports.job("success", {})["reason_code"])
        with closing(self.store.connect()) as db:
            exported = "\n".join(db.iterdump())
        for secret in ("secret-key", "private-text", "secret-trace", "private-input", "<script>"):
            self.assertNotIn(secret, exported)

    def test_categories_are_evidence_based_and_unknown_is_not_invented(self):
        examples = [("required input is missing", "missing_input"), ("invalid parameter", "workflow_parameters"),
                    ("HTTP 401", "api_auth"), ("HTTP 429", "api_rate_limit"),
                    ("insufficient_quota", "api_quota"), ("HTTP 503", "service_error"),
                    ("cloud generation failed", "cloud_failed"),
                    ("request timed out", "network_timeout"), ("cannot allocate memory", "memory"),
                    ("CUDA out of memory", "vram"), ("No space left on device", "disk")]
        for message, reason in examples:
            with self.subTest(reason=reason):
                evidence = json.dumps(["execution_error", {"exception_message": message}])
                self.assertEqual(reason, diagnose("failed", evidence)["reason_code"])
        self.assertEqual("unknown", diagnose("failed", "a random user prompt HTTP 429")["reason_code"])
        self.assertEqual("unknown", diagnose("failed", "x" * 20000)["reason_code"])
        self.assertIsNone(diagnose("failed", repr(("execution_error", {"node_id": "API_KEY_secret"})))["node_id"])
        self.assertEqual("unknown", diagnose("failed", "__import__('os').system('bad')")["reason_code"])

    def test_missing_and_locked_source_recovers_without_clearing_index(self):
        insert_job(self.source_path, "preserved")
        self.engine.tick(now=1000)
        saved = self.root / "temporarily-away.sqlite3"
        os.rename(self.source_path, saved)
        self.assertFalse(self.engine.tick(now=1005)["ok"])
        self.assertEqual(1, self.reports.jobs({}, {})["total"])
        os.rename(saved, self.source_path)
        self.assertTrue(self.engine.tick(now=1010)["ok"])

    def test_actual_sqlite_exclusive_lock_is_retried(self):
        insert_job(self.source_path, "preserved")
        self.engine.tick(now=1000)
        with closing(sqlite3.connect(self.source_path)) as writer:
            writer.execute("PRAGMA journal_mode=DELETE")
            writer.execute("BEGIN EXCLUSIVE")
            self.assertFalse(self.engine.tick(now=1005)["ok"])
            self.assertEqual(1000, self.store.sync_status()["last_success_at"])
            self.assertEqual(1, self.reports.jobs({}, {})["total"])
            writer.commit()
        self.assertTrue(self.engine.tick(now=1010)["ok"])

    def test_unknown_schema_and_malformed_evidence_degrade_safely(self):
        malformed = repr(("execution_error", {"node_type": [], "provider": {}, "exception_message": "HTTP 429"}))
        self.assertEqual("api_rate_limit", diagnose("failed", malformed)["reason_code"])
        self.assertEqual("状态待核对", diagnose("future_state", malformed)["summary"])
        self.execute("ALTER TABLE scheduler_jobs RENAME COLUMN owner_id TO legacy_owner")
        result = self.engine.tick(now=1000)
        self.assertEqual("missing_columns:owner_id", result["error_code"])
        self.assertIsNone(self.store.sync_status()["last_success_at"])

    def test_reject_unknown_monitor_schema(self):
        with closing(self.store.connect()) as db:
            db.execute("UPDATE monitor_meta SET value='99' WHERE key='schema_version'")
            db.commit()
        with self.assertRaises(ValueError):
            Store(self.store.path)


if __name__ == "__main__":
    unittest.main()
