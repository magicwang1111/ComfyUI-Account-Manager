import hashlib
import importlib.util
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'utils' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


storage = load('checkpoint_storage')
Scheduler = load('scheduler_store').SchedulerStore
Agents = load('agent_tasks').AgentTaskStore
History = load('history_store').HistoryStore
Calls = load('cloud_calls').CloudCallStore
GIB = storage.GIB


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.scheduler = Scheduler(self.root / 'scheduler.db')
        self.agents = Agents(self.root / 'agents.db')
        self.history = History(self.root / 'history.db')
        self.calls = Calls(self.scheduler.database)
        self.storage = storage.CheckpointStorage(self.scheduler, self.root / 'checkpoints',
                                                 self.agents.path, self.history.database, self.root / 'output',
                                                 job_bytes=6 * GIB, delivery_bytes=2 * GIB)
        self.scheduler.disk_budget = self.storage
        self.free = patch.object(storage.shutil, 'disk_usage', return_value=SimpleNamespace(free=100 * GIB))
        self.disk = self.free.start()

    def tearDown(self):
        self.free.stop()
        self.temp.cleanup()

    def job(self, prompt_id, status='completed', finished=None):
        self.scheduler.enqueue((0, prompt_id, {}, {}, [], {}), 'user', 8180)
        with closing(self.scheduler._connect()) as db:
            db.execute('UPDATE scheduler_jobs SET status=?,finished_at=? WHERE prompt_id=?',
                       (status, finished or time.time(), prompt_id))
        directory = self.storage.root / hashlib.sha256(prompt_id.encode()).hexdigest()
        directory.mkdir()
        (directory / 'test.pt').write_bytes(b'x' * 1024)
        self.history.save(prompt_id, {'status': {'status_str': 'success'}, 'outputs': {'text': ['ok']}}, 100)
        return directory

    def reserve(self, prompt_id):
        with closing(self.scheduler._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            self.assertTrue(self.storage.reserve(db, prompt_id))
            db.execute('COMMIT')

    def test_global_sweep_interval_and_notification(self):
        peer = storage.CheckpointStorage(self.scheduler, self.storage.root, self.agents.path,
                                         self.history.database, self.root / 'output')
        with patch.object(storage.CheckpointStorage, 'sweep', return_value=[]) as sweep:
            self.assertEqual(self.storage._scheduled_sweep(False), [])
            self.assertIsNone(peer._scheduled_sweep(True))
            with patch.object(storage.time, 'time', return_value=time.time() + 65):
                self.assertIsNone(peer._scheduled_sweep(False))
                self.assertEqual(peer._scheduled_sweep(True), [])
            self.assertEqual(sweep.call_count, 2)

    def test_unlink_runs_after_scheduler_commit(self):
        self.job('detach')
        unlink = Path.unlink
        def check(path):
            with closing(self.scheduler._connect()) as db:
                db.execute('PRAGMA busy_timeout=0')
                db.execute('BEGIN IMMEDIATE')
                db.execute('ROLLBACK')
            unlink(path)
        with patch.object(Path, 'unlink', check):
            self.assertEqual(self.storage.collect_one('detach')['reclaimed'], 1024)

    def test_reference_added_between_checks_retains_directory(self):
        directory = self.job('race')
        with patch.object(self.storage, '_reason', side_effect=['', 'worker_reference']):
            self.assertEqual(self.storage.collect_one('race')['reason'], 'worker_reference')
        self.assertTrue((directory / 'test.pt').exists())

    def test_agent_lookup_uses_workflow_index(self):
        with closing(self.storage._connect_collection()) as db:
            plan = db.execute("EXPLAIN QUERY PLAN SELECT 1 FROM agents.agent_tasks t "
                              "CROSS JOIN agents.agent_children c ON t.id=c.task_id "
                              "WHERE json_extract(t.job,'$.workflow_prompt_id')=?", ('p',)).fetchall()
            self.assertIn('agent_workflow_prompt', str([row[-1] for row in plan]))
            self.assertFalse(any('SCAN ' in row[-1] for row in plan))

    def test_pending_history_holds_checkpoints_until_acknowledged(self):
        directory = self.job("pending")
        self.history.stage("claim", "pending", {"user_id": "user"})
        self.assertEqual(self.storage.collect_one("pending")["reason"], "pending_history")
        self.assertTrue(directory.exists())
        self.assertTrue(self.history.acknowledge("claim", "pending", "user"))
        self.assertEqual(self.storage.collect_one("pending")["reclaimed"], 1024)

    def test_terminal_policy_and_dry_run(self):
        for state, allowed in [('completed', True), ('cancelled', True), ('failed', False),
                               ('waiting', False), ('running', False), ('queued', False), ('worker_lost', False)]:
            with self.subTest(state=state):
                directory = self.job(state, state)
                self.assertEqual(self.storage.collect_one(state, dry_run=True)['reason'] == 'eligible', allowed)
                self.assertTrue(directory.exists())
                result = self.storage.collect_one(state)
                self.assertEqual(result['reclaimed'], 1024 if allowed else 0)
                self.assertEqual(directory.exists(), not allowed)
        self.job('old_failed', 'failed', time.time() - 86401)
        self.assertEqual(self.storage.collect_one('old_failed')['reclaimed'], 1024)

    def test_cloud_unknown_and_worker_references_keep_files(self):
        for state in ('staged', 'submitting', 'polling', 'receiving', 'submission_unknown'):
            self.job(state)
            call = self.calls.stage(prompt_id=state, owner_id='user', node_id='n', list_index=0,
                                    operation_index=0, provider='opc', adapter_version='1', request_fingerprint=state)
            with closing(self.scheduler._connect()) as db:
                db.execute('UPDATE scheduler_cloud_calls SET state=? WHERE call_id=?', (state, call['call_id']))
            self.assertEqual(self.storage.collect_one(state)['reason'], 'cloud_reference')
        self.job('worker')
        self.scheduler.register_worker(8180, 123)
        with closing(self.scheduler._connect()) as db:
            db.execute("UPDATE scheduler_workers SET active_prompt_id='worker'")
        self.assertEqual(self.storage.collect_one('worker')['reason'], 'worker_reference')

    def test_agent_recovery_and_children_keep_files(self):
        self.job('parent')
        task = self.agents.create('user', 'key', {'workflow_prompt_id': 'parent'})
        self.assertEqual(self.storage.collect_one('parent')['reason'], 'agent_reference')
        with closing(self.agents.connect()) as db, db:
            db.execute("UPDATE agent_tasks SET state='recovery_required'")
        self.assertEqual(self.storage.collect_one('parent')['reason'], 'agent_reference')
        with closing(self.agents.connect()) as db, db:
            db.execute("UPDATE agent_tasks SET state='completed'")
            db.execute('INSERT INTO agent_children VALUES (?,?,?,?,?)', (task['id'], 'key', 'fp', 'child', '{}'))
        self.assertEqual(self.storage.collect_one('parent')['reason'], 'child_reference')

    def test_delivery_must_be_persistent_and_present(self):
        directory = self.job('p')
        reference = {'filename': 'result.mp4', 'subfolder': '', 'type': 'output'}
        source = {'filename': 'reference.mp4', 'subfolder': '', 'type': 'input'}
        self.history.save('p', {'status': {'status_str': 'success'},
                                'outputs': {'images': [reference], 'source': [source]}}, 100)
        self.assertEqual(self.storage.collect_one('p')['reason'], 'output_missing_or_temporary')
        self.storage.output_dir.mkdir()
        output = self.storage.output_dir / 'result.mp4'
        output.write_bytes(b'video')
        self.assertEqual(self.storage.collect_one('p')['reclaimed'], 1024)
        self.assertFalse(directory.exists())
        self.assertTrue(output.exists())

    def test_unknown_and_unexpected_files_are_retained(self):
        directory = self.job('p')
        (directory / 'unrecognized.bin').write_bytes(b'keep')
        self.assertEqual(self.storage.collect_one('p')['reason'], 'unknown_file')
        orphan = self.storage.root / 'orphan'
        orphan.mkdir()
        self.assertIn('unknown_owner', [r['reason'] for r in self.storage.sweep()])
        self.assertTrue(orphan.exists())

    def test_eight_workers_cannot_oversubscribe(self):
        self.disk.return_value.free = 22 * GIB
        for index in range(8):
            self.scheduler.enqueue((index, str(index), {}, {}, [], {}), str(index), 8180)
        barrier = threading.Barrier(8)

        def claim(index):
            barrier.wait()
            return self.scheduler.claim(8180 + index, index + 1)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(claim, range(8)))
        self.assertEqual(sum(r is not None for r in results), 2)
        self.assertTrue(self.scheduler.get_job('2')['disk_wait'])
        self.disk.return_value.free = 28 * GIB
        self.assertIsNotNone(self.scheduler.claim(8190, 99))

    def test_one_gib_default_admits_eight_jobs_with_eighteen_gib_free(self):
        self.scheduler.disk_budget = storage.CheckpointStorage(
            self.scheduler, self.storage.root, self.agents.path, self.history.database, self.storage.output_dir)
        self.disk.return_value.free = 18 * GIB
        for index in range(9):
            self.scheduler.enqueue((index, str(index), {}, {}, [], {}), str(index), 8180)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda i: self.scheduler.claim(8180 + i, i + 1), range(8)))
        self.assertEqual(sum(r is not None for r in results), 8)
        self.assertIsNone(self.scheduler.claim(8190, 99))

    def test_one_gib_default_grows_for_large_write_and_keeps_floor(self):
        self.storage = storage.CheckpointStorage(
            self.scheduler, self.storage.root, self.agents.path, self.history.database, self.storage.output_dir)
        self.scheduler.disk_budget = self.storage
        self.job('p', 'running')
        self.reserve('p')
        self.disk.return_value.free = 13 * GIB
        self.storage.before_write('p', 2 * GIB)
        self.storage.written('p', 2 * GIB)
        self.disk.return_value.free -= 2 * GIB
        self.assertTrue(self.storage.before_submit('p'))
        with closing(self.scheduler._connect()) as db:
            self.assertEqual(db.execute('SELECT remaining FROM scheduler_disk_reservations').fetchone()[0], GIB)
        with self.assertRaises(OSError):
            self.storage.before_write('p', 2 * GIB)

    def test_write_growth_is_reserved_and_paid_submit_stops(self):
        self.job('p', 'running')
        self.reserve('p')
        self.storage.before_write('p', GIB)
        self.storage.written('p', GIB)
        with closing(self.scheduler._connect()) as db:
            self.assertEqual(db.execute('SELECT remaining FROM scheduler_disk_reservations').fetchone()[0], 5 * GIB)
        self.disk.return_value.free = 14 * GIB
        self.assertFalse(self.storage.before_submit('p'))
        with self.assertRaises(OSError):
            self.storage.before_write('p', 8 * GIB)

    def test_collection_is_serialized_across_instances(self):
        self.job('p')
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.storage.collect_one('p'), range(8)))
        self.assertEqual(sum(r['reclaimed'] for r in results), 1024)

    def test_reserved_delivery_continues_when_new_admissions_stop(self):
        self.job('paid', 'queued')
        self.reserve('paid')
        self.storage.written('paid', 4 * GIB)
        self.job('other', 'waiting')
        self.reserve('other')
        self.disk.return_value.free = 13 * GIB
        self.assertFalse(self.storage.before_submit('paid'))
        self.assertIsNotNone(self.scheduler.claim(8180, 123))
        self.storage.before_write('paid', GIB, delivery=True)
        self.storage.written('paid', GIB)
        # Saving the delivered file reference must use the remaining allocation,
        # not demand another complete delivery buffer after the video is saved.
        self.storage.before_write('paid', 65536)
        self.storage.written('paid', 65536)
        with self.assertRaises(OSError):
            self.storage.before_write('paid', 4 * GIB, delivery=True)

    def test_concurrent_writes_cannot_cross_reserve_after_external_disk_growth(self):
        for name in ('one', 'two'):
            self.job(name, 'running')
            self.reserve(name)
        self.disk.return_value.free = 11 * GIB
        self.storage.before_write('one', GIB, delivery=True)
        with self.assertRaises(OSError):
            self.storage.before_write('two', GIB, delivery=True)
        self.storage.written('one', 0)
        self.storage.before_write('two', GIB, delivery=True)

    def test_failed_retention_releases_unused_budget_but_not_files(self):
        directory = self.job('p', 'failed')
        self.reserve('p')
        self.assertEqual(self.storage.collect_one('p')['reason'], 'failed_retention_24h')
        self.assertTrue(directory.exists())
        with closing(self.scheduler._connect()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM scheduler_disk_reservations').fetchone()[0], 0)

    def test_budget_retries_lock_without_double_accounting(self):
        self.job('p', 'running')
        self.reserve('p')
        self.scheduler.busy_timeout_ms = 25
        for operation in (lambda: self.storage.before_submit('p'),
                          lambda: self.storage.before_write('p', GIB),
                          lambda: self.storage.written('p', GIB)):
            with self.subTest(operation=operation), closing(self.scheduler._connect()) as blocker:
                blocker.execute('BEGIN IMMEDIATE')
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(operation)
                    try:
                        time.sleep(0.25)
                        self.assertFalse(future.done(), 'transient contention must wait rather than fail the node')
                    finally:
                        blocker.execute('ROLLBACK')
                    future.result(timeout=3)
        with closing(self.scheduler._connect()) as db:
            row = db.execute('SELECT remaining,inflight FROM scheduler_disk_reservations').fetchone()
            self.assertEqual(tuple(row), (5 * GIB, 0))

    def test_budget_persistent_lock_fails_closed_at_deadline(self):
        self.job('p', 'running')
        self.reserve('p')
        self.scheduler.busy_timeout_ms = 25
        with closing(self.scheduler._connect()) as blocker, patch.object(storage, 'LOCK_WAIT_SECONDS', 0.1):
            blocker.execute('BEGIN IMMEDIATE')
            with self.assertRaises(TimeoutError):
                self.storage.before_write('p', GIB)
            blocker.execute('ROLLBACK')
        with closing(self.scheduler._connect()) as db:
            row = db.execute('SELECT remaining,inflight FROM scheduler_disk_reservations').fetchone()
            self.assertEqual(tuple(row), (6 * GIB, 0))

    def test_preview_does_not_acquire_writers_and_collector_yields_to_history_writer(self):
        directory = self.job('p')
        self.scheduler.busy_timeout_ms = 25
        with closing(sqlite3.connect(self.history.database, isolation_level=None)) as history:
            history.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.storage.collect_one('p', dry_run=True)['reason'], 'eligible')
            self.assertEqual(self.storage.collect_one('p')['reason'], 'database_busy')
            self.assertTrue(directory.exists())
            # The failed multi-database BEGIN must release its partial lock.
            with closing(self.scheduler._connect()) as scheduler:
                scheduler.execute('BEGIN IMMEDIATE')
                scheduler.execute('ROLLBACK')
            history.execute('ROLLBACK')
        self.assertEqual(self.storage.collect_one('p')['reclaimed'], 1024)

    def test_budget_does_not_retry_non_contention_database_errors(self):
        with patch.object(self.scheduler, '_connect') as connect:
            db = connect.return_value
            error = sqlite3.OperationalError('disk I/O error')
            error.sqlite_errorcode = sqlite3.SQLITE_IOERR
            db.execute.side_effect = [None, error]
            with self.assertRaisesRegex(sqlite3.OperationalError, 'disk I/O error'):
                self.storage.before_submit('p')
            self.assertEqual(db.execute.call_count, 2)


if __name__ == '__main__':
    unittest.main()
