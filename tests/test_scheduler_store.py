import os
import importlib.util
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from contextlib import closing
from pathlib import Path

module_path = Path(__file__).parents[1] / "utils" / "scheduler_store.py"
spec = importlib.util.spec_from_file_location("scheduler_store", module_path)
scheduler_store = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scheduler_store)

CANCELLED = scheduler_store.CANCELLED
WORKER_LOST = scheduler_store.WORKER_LOST
SchedulerStore = scheduler_store.SchedulerStore
is_sqlite_busy = scheduler_store.is_sqlite_busy


def queue_item(number: float, prompt_id: str, client_id: str = "") -> tuple:
    extra = {"client_id": client_id} if client_id else {}
    return (number, prompt_id, {"1": {"class_type": "Test"}}, extra, ["1"], {})


class SchedulerStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = os.path.join(self.temp_dir.name, "scheduler.sqlite3")
        self.store = SchedulerStore(self.database, max_concurrent_jobs_per_user=6)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_drain_and_concurrent_claims_share_the_same_writer_lock(self):
        self.store.register_worker(8180, 100, worker_epoch='one')
        self.store.register_worker(8181, 101, worker_epoch='two')
        self.store.enqueue(queue_item(1, 'job'), 'alice', 443, request_source='web')
        with closing(self.store._connect()) as db:
            db.execute('INSERT INTO scheduler_draining_workers VALUES(8180)')
        self.assertIsNone(self.store.claim(8180, 100, worker_epoch='one', with_claim=True, respect_draining=True))
        self.assertIsNone(self.store.get_job('job')['worker_port'])
        item, claim = self.store.claim(8181, 101, worker_epoch='two', with_claim=True, respect_draining=True)
        self.assertEqual(item[1], 'job')
        self.assertEqual(self.store.get_job('job')['worker_port'], 8181)
        with closing(self.store._connect()) as db:
            db.execute('INSERT INTO scheduler_draining_workers VALUES(8181)')
        self.assertTrue(self.store.complete('job', 8181, True, claim_id=claim))

    def test_source_retained_independent_of_payload_and_resource_class(self):
        for channel in ('web','api','internal',None):
            pid=str(channel)
            item=queue_item(1,pid)
            item[3]['request_source']='web'
            self.store.enqueue(item,'alice',8180,resource_class='api',request_source=channel)
            self.assertEqual(self.store.get_job(pid)['request_source'],channel)

    def test_cancel_audit_tracks_authenticated_request_targets_not_body_identity(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from aiohttp.test_utils import make_mocked_request
        spec = importlib.util.spec_from_file_location('routes', module_path.with_name('distributed_routes.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        users = SimpleNamespace(get_user=lambda user_id: (user_id, {'admin': user_id == 'admin'}))
        routes = module.DistributedRoutes(self.store, None, users, 8180, 60)
        self.store.enqueue(queue_item(0, 'p1'), 'alice', 8180)
        self.store.enqueue(queue_item(1, 'p2'), 'bob', 8181)
        self.store.claim(8183, 100)

        async def request(path, actor, data):
            req = make_mocked_request('POST', path)
            req['user_id'] = actor
            req.read = AsyncMock(return_value=json.dumps(data).encode())
            await routes._audit_cancel(req)

        asyncio.run(request('/api/jobs/p1/cancel', 'alice', {}))
        asyncio.run(request('/api/jobs/cancel', 'bob', {'job_ids':['p1','p2','p2'], 'user_id':'admin'}))
        asyncio.run(request('/api/interrupt', 'admin', {}))
        asyncio.run(request('/queue', 'admin', {'clear':True}))
        with closing(self.store._connect()) as db:
            rows = db.execute('SELECT * FROM scheduler_cancel_requests ORDER BY sequence').fetchall()
        self.assertEqual([('p1','alice'),('p2','bob'),('p1','admin'),('p2','admin')],
                         [(r['prompt_id'],r['actor_id']) for r in rows])
        self.assertEqual(8183, rows[0]['worker_port'])
        self.assertEqual('running', self.store.get_job('p1')['status'])

    def test_each_suspend_starts_a_wait_round_that_resume_must_match(self):
        self.store.register_worker(8180, 100)
        self.store.enqueue(queue_item(0, "p1"), "alice", 8180)
        self.store.claim(8180, 100)
        self.store.suspend("p1", 8180)
        first = self.store.waiting_jobs()
        self.assertEqual([("p1", 1)], [(job["prompt_id"], job["wait_round"]) for job in first])

        self.assertTrue(self.store.resume("p1", expected_round=1))
        self.store.claim(8180, 100)
        self.store.suspend("p1", 8180)

        self.assertFalse(self.store.resume("p1", expected_round=1), "a stale round must not wake round 2")
        self.assertEqual("waiting", self.store.get_job("p1")["status"])
        self.assertTrue(self.store.resume("p1", expected_round=2))
        self.assertFalse(self.store.resume("p1", expected_round=2), "resume happens once")

    def test_only_transient_sqlite_contention_is_retryable(self):
        self.assertTrue(is_sqlite_busy(sqlite3.OperationalError("database is locked")))
        self.assertTrue(is_sqlite_busy(sqlite3.OperationalError("database is busy")))
        self.assertFalse(is_sqlite_busy(sqlite3.OperationalError("disk I/O error")))
        self.assertFalse(is_sqlite_busy(RuntimeError("database is locked")))

    def test_idle_workers_ignore_orphan_jobs_and_require_live_compatible_capacity(self):
        self.store.register_worker(8180, 100, resource_class="api")
        self.store.enqueue(queue_item(0, "orphan"), "old-user", 8180)
        self.store.claim(8180, 100, resource_class="api")
        # Reproduce a historical running row no longer owned by the live worker.
        with closing(self.store._connect()) as connection:
            connection.execute("UPDATE scheduler_workers SET active_prompt_id = NULL WHERE port = 8180")
            connection.commit()
        self.store.register_worker(8181, 101, resource_class="api")
        self.store.enqueue(queue_item(1, "active"), "current-user", 8181)
        self.store.claim(8181, 101, resource_class="api")
        self.store.register_worker(8182, 102, resource_class="gpu")
        self.store.register_worker(8183, 103, resource_class="api")
        self.store.register_worker(8184, 104, resource_class="default")
        with closing(self.store._connect()) as connection:
            connection.execute("UPDATE scheduler_workers SET last_heartbeat = 0 WHERE port = 8183")
            connection.commit()
        self.assertEqual([8180, 8184], self.store.idle_worker_ports("api"))
        self.assertEqual("running", self.store.get_job("orphan")["status"])
        self.assertEqual([8182, 8184], self.store.idle_worker_ports("gpu"))

    def test_claims_are_unique_across_thirty_workers(self):
        for index in range(30):
            self.store.enqueue(queue_item(index, f"job-{index}"), f"user-{index}", 8180)

        claimed = []
        lock = threading.Lock()

        def claim(port):
            store = SchedulerStore(self.database, max_concurrent_jobs_per_user=6)
            store.register_worker(port, port)
            item = store.claim(port, port)
            with lock:
                claimed.append(item[1] if item else None)

        threads = [threading.Thread(target=claim, args=(8180 + i,)) for i in range(30)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(30, len(set(claimed)))
        self.assertNotIn(None, claimed)

    def test_seventh_job_waits_until_a_slot_is_released(self):
        for index in range(7):
            self.store.enqueue(queue_item(index, f"job-{index}"), "user-a", 8180)
        for index in range(7):
            self.store.register_worker(8180 + index, 100 + index)

        first_six = [self.store.claim(8180 + i, 100 + i) for i in range(6)]
        self.assertTrue(all(first_six))
        self.assertIsNone(self.store.claim(8186, 106))

        self.store.complete("job-0", 8180, succeeded=True)
        seventh = self.store.claim(8186, 106)
        self.assertEqual("job-6", seventh[1])

    def test_admin_jobs_are_not_limited(self):
        for index in range(8):
            self.store.enqueue(
                queue_item(index, f"admin-{index}"),
                "admin",
                8180,
                concurrency_exempt=True,
            )
            self.store.register_worker(8180 + index, 200 + index)
        claimed = [self.store.claim(8180 + i, 200 + i) for i in range(8)]
        self.assertTrue(all(claimed))

    def test_full_user_does_not_block_another_user(self):
        for index in range(7):
            self.store.enqueue(queue_item(index, f"a-{index}"), "user-a", 8180)
        self.store.enqueue(queue_item(100, "b-0"), "user-b", 8180)
        for index in range(7):
            self.store.register_worker(8180 + index, 300 + index)
        claimed = [self.store.claim(8180 + i, 300 + i) for i in range(7)]
        self.assertTrue(all(claimed))
        owners = [item[-1] for item in claimed]
        # user-b is served while user-a still has a backlog...
        self.assertIn("b-0", [item[1] for item in claimed])
        # ...and user-a still never exceeds its own limit.
        self.assertEqual(6, owners.count("user-a"))

    def test_five_users_can_fill_thirty_workers(self):
        for user_index in range(5):
            for job_index in range(6):
                sequence = user_index * 6 + job_index
                self.store.enqueue(
                    queue_item(sequence, f"u{user_index}-{job_index}"),
                    f"user-{user_index}",
                    8180,
                )
        claimed = []
        for worker_index in range(30):
            port = 8180 + worker_index
            self.store.register_worker(port, 500 + worker_index)
            claimed.append(self.store.claim(port, 500 + worker_index))
        self.assertTrue(all(claimed))
        self.assertEqual(30, len({item[1] for item in claimed}))

    def test_new_user_is_not_starved_by_an_older_backlog(self):
        for index in range(6):
            self.store.enqueue(queue_item(index, f"a-{index}"), "user-a", 8180)
        for index in range(6):
            self.store.register_worker(8180 + index, 100 + index)
        for index in range(6):
            self.assertIsNotNone(self.store.claim(8180 + index, 100 + index))

        for index in range(6, 16):
            self.store.enqueue(queue_item(index, f"a-{index}"), "user-a", 8180)
        self.store.enqueue(queue_item(100, "b-0"), "user-b", 8180)

        self.store.complete("a-0", 8180, succeeded=True)
        claimed = self.store.claim(8180, 100)
        self.assertEqual("b-0", claimed[1])

    def test_users_rotate_when_everyone_has_a_backlog(self):
        for user in ("user-a", "user-b"):
            for index in range(4):
                # Identical priority so only the scheduler's fairness decides the order.
                self.store.enqueue(queue_item(0, f"{user}-{index}"), user, 8180)
        for index in range(8):
            self.store.register_worker(8180 + index, 300 + index)

        claimed = [self.store.claim(8180 + i, 300 + i) for i in range(8)]
        self.assertTrue(all(claimed))
        owners = [item[-1] for item in claimed]
        for window in range(0, 8, 2):
            self.assertEqual(
                {"user-a", "user-b"},
                set(owners[window:window + 2]),
                f"users should alternate, got {owners}",
            )

    def test_long_running_live_job_is_not_reaped(self):
        self.store.register_worker(8180, 100, resource_class="api")
        self.store.enqueue(queue_item(0, "slow"), "user-a", 8180)
        self.assertIsNotNone(self.store.claim(8180, 100, resource_class="api"))
        # A video generation can legitimately run for half an hour.
        with closing(self.store._connect()) as connection:
            connection.execute(
                "UPDATE scheduler_jobs SET started_at = ?, heartbeat_at = ? WHERE prompt_id = 'slow'",
                (time.time() - 45 * 60, time.time()),
            )

        lost = self.store.heartbeat(8180, 100, stale_seconds=60, resource_class="api")

        self.assertEqual([], lost)
        self.assertEqual("running", self.store.get_job("slow")["status"])

    def test_long_running_job_is_reaped_once_its_worker_stops_beating(self):
        self.store.register_worker(8180, 100, resource_class="api")
        self.store.enqueue(queue_item(0, "abandoned"), "user-a", 8180)
        self.assertIsNotNone(self.store.claim(8180, 100, resource_class="api"))
        # Started long ago and last confirmed alive well past the grace period:
        # the attribution vanished, so the grace period has already elapsed.
        with closing(self.store._connect()) as connection:
            connection.execute(
                "UPDATE scheduler_jobs SET started_at = ?, heartbeat_at = ? WHERE prompt_id = 'abandoned'",
                (time.time() - 45 * 60, time.time() - 15 * 60),
            )
            connection.execute(
                "UPDATE scheduler_workers SET active_prompt_id = NULL WHERE port = 8180"
            )

        lost = self.store.heartbeat(8181, 101, stale_seconds=60, resource_class="api")

        self.assertIn("abandoned", lost)
        self.assertEqual(WORKER_LOST, self.store.get_job("abandoned")["status"])

    def test_old_worker_cannot_reclaim_reused_pid_or_overwrite_registration(self):
        store = self.store
        store.register_worker(8180, 100, worker_epoch="old", started_at=10)
        store.register_worker(8180, 100, worker_epoch="new", started_at=20)
        store.enqueue(queue_item(1, "new-job"), "alice", 8180)
        store.claim(8180, 100, worker_epoch="new")
        store.register_worker(8180, 100, worker_epoch="new", started_at=20)
        for action in (lambda: store.heartbeat(8180, 100, 60, worker_epoch="old"),
                       lambda: store.claim(8180, 100, worker_epoch="old"),
                       lambda: store.register_worker(8180, 100, worker_epoch="old", started_at=10),
                       lambda: store.heartbeat(8180, 101, 60)):
            with self.assertRaises(scheduler_store.WorkerReplaced):
                action()
        with closing(store._connect()) as db:
            row = db.execute("SELECT worker_epoch,active_prompt_id FROM scheduler_workers").fetchone()
            self.assertEqual(tuple(row), ("new", "new-job"))

    def test_heartbeat_retries_only_busy_begin(self):
        db = Mock()
        busy = sqlite3.OperationalError('database is locked')
        with patch.object(scheduler_store.time, 'sleep') as sleep:
            db.execute.side_effect = [None, busy, None, None]
            scheduler_store._begin_heartbeat(db)
            sleep.assert_called_once()
            db.execute.side_effect = [None, busy] * 4
            with self.assertRaises(sqlite3.OperationalError):
                scheduler_store._begin_heartbeat(db)
            self.assertEqual(sleep.call_count, 4)
            db.execute.side_effect = [None, sqlite3.OperationalError('disk I/O error')]
            with self.assertRaisesRegex(sqlite3.OperationalError, 'disk I/O'):
                scheduler_store._begin_heartbeat(db)
            self.assertEqual(sleep.call_count, 4)

    def test_heartbeat_slots_and_periodic_job_coalescing(self):
        slots = [scheduler_store._beat_delay(port, 5, 100) for port in range(8180, 8188)]
        self.assertEqual(sorted(slots), [i*5/8 for i in range(1,9)])
        self.store.register_worker(8180, 100)
        self.store.enqueue(queue_item(0, 'running'), 'a', 8180)
        self.store.claim(8180, 100)
        start = self.store.get_job('running')['heartbeat_at']
        for elapsed in (5, 10, 15):
            with patch.object(scheduler_store.time, 'time', return_value=start+elapsed):
                self.store.heartbeat(8180, 100, 60, job_refresh_seconds=15)
            with closing(self.store._connect()) as db:
                self.assertEqual(db.execute('SELECT last_heartbeat FROM scheduler_workers').fetchone()[0], start+elapsed)
            self.assertEqual(self.store.get_job('running')['heartbeat_at'], start if elapsed < 15 else start+15)

    def test_heartbeat_refreshes_the_running_job(self):
        self.store.register_worker(8180, 100, resource_class="api")
        self.store.enqueue(queue_item(0, "beating"), "user-a", 8180)
        self.assertIsNotNone(self.store.claim(8180, 100, resource_class="api"))
        claimed_at = self.store.get_job("beating")["heartbeat_at"]

        time.sleep(0.01)
        self.store.heartbeat(8180, 100, stale_seconds=60, resource_class="api")

        self.assertGreater(self.store.get_job("beating")["heartbeat_at"], claimed_at)

    def test_orphaned_running_job_is_reaped_and_frees_the_owner_slot(self):
        self.store.register_worker(8180, 100, resource_class="api")
        self.store.enqueue(queue_item(0, "orphan"), "user-a", 8180)
        self.assertIsNotNone(self.store.claim(8180, 100, resource_class="api"))

        # Simulate the leftover of an older process: RUNNING and long started,
        # but no worker points at it any more.
        with closing(self.store._connect()) as connection:
            connection.execute(
                "UPDATE scheduler_workers SET active_prompt_id = NULL WHERE port = 8180"
            )
            connection.execute(
                "UPDATE scheduler_jobs SET started_at = ?, heartbeat_at = ? WHERE prompt_id = 'orphan'",
                (time.time() - 30 * 86400, time.time() - 30 * 86400),
            )

        lost = self.store.heartbeat(8180, 100, stale_seconds=60, resource_class="api")

        self.assertIn("orphan", lost)
        self.assertEqual(WORKER_LOST, self.store.get_job("orphan")["status"])
        self.store.enqueue(queue_item(1, "fresh"), "user-a", 8180)
        self.assertEqual("fresh", self.store.claim(8180, 100, resource_class="api")[1])

    def test_live_job_is_not_reaped(self):
        self.store.register_worker(8180, 100, resource_class="api")
        self.store.enqueue(queue_item(0, "live"), "user-a", 8180)
        self.assertIsNotNone(self.store.claim(8180, 100, resource_class="api"))

        lost = self.store.heartbeat(8180, 100, stale_seconds=60, resource_class="api")

        self.assertEqual([], lost)
        self.assertEqual("running", self.store.get_job("live")["status"])

    def test_recently_started_orphan_gets_a_grace_period(self):
        self.store.register_worker(8180, 100, resource_class="api")
        self.store.enqueue(queue_item(0, "young"), "user-a", 8180)
        self.assertIsNotNone(self.store.claim(8180, 100, resource_class="api"))
        with closing(self.store._connect()) as connection:
            connection.execute(
                "UPDATE scheduler_workers SET active_prompt_id = NULL WHERE port = 8180"
            )

        lost = self.store.heartbeat(8180, 100, stale_seconds=60, resource_class="api")

        self.assertEqual([], lost)
        self.assertEqual("running", self.store.get_job("young")["status"])

    def test_cancel_only_affects_visible_queued_job(self):
        self.store.enqueue(queue_item(1, "a"), "user-a", 8180)
        self.assertFalse(self.store.cancel("a", "user-b", admin=False))
        self.assertTrue(self.store.cancel("a", "user-a", admin=False))
        self.assertEqual(CANCELLED, self.store.get_job("a")["status"])

    def test_observer_tracks_actual_thread_and_heartbeat_independently(self):
        worker = scheduler_store.WorkerHeartbeat(self.store, 8180, 5, 60)
        worker.registration_epoch = worker.worker_epoch
        self.store.register_worker(8180, worker.pid, worker_epoch=worker.worker_epoch)
        self.assertEqual(worker.snapshot()["thread"], "unobserved")
        ready, release = threading.Event(), threading.Event()

        def consume():
            worker.observe("claim")
            ready.set()
            release.wait(5)

        thread = threading.Thread(target=consume)
        thread.start()
        self.assertTrue(ready.wait(2))
        self.assertEqual(worker.snapshot()["thread"], "alive")
        release.set()
        thread.join(2)
        worker._beat()
        snap = worker.snapshot()
        self.assertEqual(snap["thread"], "dead")
        self.assertIsNotNone(snap["heartbeat_success"])
        self.assertEqual(worker.snapshot()["dead_at"], snap["dead_at"])
        worker.observe("claim")
        self.assertEqual(worker.snapshot()["thread"], "identity_conflict")

    def test_dead_consumer_quarantine_survives_registration(self):
        from unittest.mock import patch
        with patch.dict(os.environ, AM_WORKER_OWNERSHIP="1", AM_WORKER_ISOLATE="1"):
            worker = scheduler_store.WorkerHeartbeat(self.store, 8180, 5, 60)
        self.store.register_worker(8180, worker.pid, worker_epoch=worker.worker_epoch, started_at=10)
        thread = threading.Thread(target=worker.observe, args=("claim",))
        thread.start()
        thread.join()
        self.assertEqual(worker.snapshot()["quarantine_reason"], "dead")
        worker._beat()
        self.assertEqual(self.store.quarantine_reason(8180), "dead")
        self.store.register_worker(8180, worker.pid, worker_epoch="next", started_at=20)
        self.store.enqueue(queue_item(1, "probe"), "alice", 8180)
        self.assertIsNone(self.store.claim(8180, worker.pid, worker_epoch="next"))
        self.assertNotIn(8180, self.store.idle_worker_ports("default"))
        self.assertNotIn(8180, self.store.worker_ports())
        self.assertFalse(self.store.quarantine(8180, worker.pid, worker.worker_epoch, "blocked"))
        self.assertEqual(self.store.quarantine_reason(8180), "dead")

    def test_worker_file_updates_while_sqlite_is_locked(self):
        path = module_path.parents[1] / "monitor" / "connection_storage.py"
        spec = importlib.util.spec_from_file_location("worker_storage", path)
        storage = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(storage)
        worker = scheduler_store.WorkerHeartbeat(self.store, 8180, 5, 60)
        root = Path(self.temp_dir.name)
        with closing(self.store._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            worker.observe("claim")
            observer = storage.start_worker_observer(worker, root, 0.01)
            try:
                deadline = time.monotonic() + 3
                while not (root / "worker-8180.json").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
            finally:
                worker.stop()
                observer.join(2)
            snapshot = json.loads((root / "worker-8180.json").read_text())
            self.assertEqual(snapshot["thread"], "alive")
            self.assertEqual(snapshot["worker_epoch"], worker.worker_epoch)
            self.assertFalse(observer.is_alive())

    def test_busy_writer_preserves_only_current_live_claim(self):
        from functools import partial
        from monitor.connection_storage import atomic_json, live_pulse
        root = Path(self.temp_dir.name)
        worker = scheduler_store.WorkerHeartbeat(self.store, 8180, 1, 60)
        worker.registration_epoch = worker.worker_epoch
        worker.start()
        self.addCleanup(worker._thread.join, 3)
        self.addCleanup(worker.stop)
        worker.observe('claim')
        self.store.enqueue(queue_item(1, 'job'), 'alice', 8180)
        _, claim = self.store.claim(8180, worker.pid, with_claim=True, worker_epoch=worker.worker_epoch)
        worker.observe('callback', claim)
        self.store.register_worker(8181, 123)
        self.store.live_pulse = partial(live_pulse, root, proc=root)
        proc = root / str(worker.pid)
        proc.mkdir()
        (proc / 'stat').write_text('1 (name) S ' + '0 ' * 18 + '123')
        path = root / 'worker-8180.json'
        with closing(self.store._connect()) as db:
            db.execute('UPDATE scheduler_workers SET last_heartbeat=last_heartbeat-230 WHERE port=8180')
            row = dict(db.execute('SELECT * FROM scheduler_workers WHERE port=8180').fetchone())
            db.execute('BEGIN IMMEDIATE')
            deadline = time.monotonic() + 5
            while not worker.snapshot()['writer_busy_at'] and time.monotonic() < deadline:
                time.sleep(.02)
            sample = dict(worker.snapshot(), lifecycle=f'{worker.pid}:123')
            self.assertTrue(sample['writer_busy_at'])
            self.assertNotIn(claim, json.dumps(sample))
            # Idle polls must work without competing for the lock.
            self.assertIsNone(self.store.claim(8181, 123, with_claim=True))
            db.execute('ROLLBACK')
        worker.stop()
        worker._thread.join(3)
        for edit in ({'at': time.time()-20}, {'at': time.time()+10}, {'writer_busy_at': None},
                     {'claim_digest': 'wrong'}, {'worker_epoch': 'a'*32}, {'started_at': 1},
                     {'phase': 'blocked'}, {'thread': 'dead'}, {'lifecycle': 'reused'}):
            atomic_json(path, sample | edit)
            self.assertFalse(self.store.live_pulse(row, time.time()), edit)
        atomic_json(path, sample)
        self.assertTrue(self.store.live_pulse(row, time.time()))
        self.assertEqual([], self.store.heartbeat(8181, 123, 60))
        self.assertEqual('running', self.store.get_job('job')['status'])
        (proc / 'stat').unlink()
        self.assertEqual(['job'], self.store.heartbeat(8181, 123, 60))
        self.assertFalse(self.store.complete('job', 8180, True, claim_id=claim))

    def test_completion_waits_for_writer_and_never_double_publishes(self):
        from concurrent.futures import ThreadPoolExecutor
        self.store.enqueue(queue_item(1, 'job'), 'alice', 8180)
        _, claim = self.store.claim(8180, 123, with_claim=True)
        self.store.busy_timeout_ms = 30
        with closing(self.store._connect()) as db, ThreadPoolExecutor(1) as pool:
            db.execute('BEGIN IMMEDIATE')
            result = pool.submit(self.store.complete, 'job', 8180, True, claim_id=claim, writer_wait=3)
            time.sleep(.25)
            db.execute('ROLLBACK')
            self.assertTrue(result.result(timeout=3))
        self.assertFalse(self.store.complete('job', 8180, False, claim_id=claim))
        self.assertEqual('completed', self.store.get_job('job')['status'])

    def test_slow_loop_only_captures_frame_locations(self):
        from monitor.connection_storage import LoopPulse
        pulse = LoopPulse()
        pulse.thread_id = threading.get_ident()
        pulse.last = time.monotonic() - 4
        private_value = 'never-copy-locals'
        stack = pulse.slow_stack()
        self.assertTrue(any('test_slow_loop' in frame for frame in stack))
        self.assertNotIn(private_value, str(stack))
        self.assertNotIn(str(module_path.parent), str(stack))
        pulse.last = time.monotonic()
        self.assertEqual([], pulse.slow_stack())

    def test_visible_count_matches_scoped_queue(self):
        for i, owner in enumerate(['alice', 'alice', 'bob']):
            self.store.enqueue(queue_item(i, str(i)), owner, 8180)
        self.store.claim(8180, 123)
        for owner, admin in [('alice', False), ('bob', False), ('root', True), (None, False)]:
            self.assertEqual(sum(map(len, self.store.visible_items(owner, admin))),
                             self.store.visible_count(owner, admin))

    def test_failed_heartbeat_is_rate_limited_and_recovers(self):
        from unittest.mock import patch
        worker = scheduler_store.WorkerHeartbeat(self.store, 8180, 5, 60)
        self.store.register_worker(8180, worker.pid)
        with patch.object(self.store, "heartbeat", side_effect=sqlite3.OperationalError("secret")):
            with self.assertLogs(scheduler_store.__name__, "WARNING") as logs:
                worker._beat()
                worker._beat()
        self.assertEqual(len(logs.output), 1)
        self.assertNotIn("secret", logs.output[0])
        self.assertEqual(worker.snapshot()["heartbeat_failures"], 2)
        worker._beat()
        self.assertEqual(worker.snapshot()["heartbeat_failures"], 0)

    def test_old_round_cannot_publish_or_clear_new_claim(self):
        store = self.store
        store.enqueue(queue_item(1, "job"), "alice", 8180)
        _, first = store.claim(8180, 100, with_claim=True)
        store.suspend("job", 8180, claim_id=first)
        with self.assertRaises(scheduler_store.SuspensionConflict):
            store.suspend("job", 8180, claim_id=first)
        self.assertTrue(store.resume("job", expected_round=1))
        _, second = store.claim(8180, 100, with_claim=True)
        self.assertNotEqual(first, second)
        with self.assertRaises(scheduler_store.SuspensionConflict):
            store.suspend("job", 8180, claim_id=first)
        for _ in range(2):
            self.assertFalse(store.complete("job", 8180, True, claim_id=first))
        self.assertFalse(store.complete("job", 8181, True, claim_id=second))
        self.assertEqual(store.get_job("job")["status"], "running")
        with closing(store._connect()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM scheduler_late_results").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT claim_id FROM scheduler_workers").fetchone()[0], second)
        self.assertTrue(store.complete("job", 8180, True, claim_id=second))

    def test_stale_worker_marks_job_lost_without_requeue(self):
        self.store.enqueue(queue_item(1, "lost"), "user-a", 8180)
        self.store.register_worker(8181, 400)
        self.assertIsNotNone(self.store.claim(8181, 400))

        with closing(self.store._connect()) as connection:
            connection.execute(
                "UPDATE scheduler_workers SET last_heartbeat = ? WHERE port = 8181",
                (time.time() - 120,),
            )
        lost = self.store.heartbeat(8182, 401, stale_seconds=60)
        self.assertEqual(["lost"], lost)
        self.assertFalse(self.store.complete("lost", 8181, True))
        self.assertEqual(WORKER_LOST, self.store.get_job("lost")["status"])

        self.store.register_worker(8183, 402)
        self.assertIsNone(self.store.claim(8183, 402))

    def test_slow_log_scan_does_not_hold_writer_or_reap_refreshed_worker(self):
        from unittest.mock import patch
        log = Path(self.temp_dir.name) / "worker.log"
        log.write_text("first")
        self.store.enqueue(queue_item(0, "active"), "user", 8180)
        self.store.claim(8180, 10, log_file=str(log))
        with closing(self.store._connect()) as db:
            db.execute("UPDATE scheduler_workers SET last_heartbeat=1")
        original = self.store._log_position

        def refresh(path):
            with closing(sqlite3.connect(self.database, timeout=0)) as db, db:
                db.execute("UPDATE scheduler_workers SET last_heartbeat=?", (time.time(),))
            return original(path)

        with patch.object(self.store, "_log_position", side_effect=refresh) as read:
            self.assertEqual(self.store.heartbeat(8181, 11, 60), [])
            read.assert_called_once()
        self.assertEqual(self.store.get_job("active")["status"], "running")

    def test_stale_worker_closes_the_job_log_range(self):
        log_path = os.path.join(self.temp_dir.name, "lost-worker.log")
        with open(log_path, "wb") as log_file:
            log_file.write(b"startup\n")
        self.store.enqueue(queue_item(1, "lost-with-log"), "user-a", 8180)
        self.store.register_worker(8181, 400)
        self.store.claim(8181, 400, log_file=log_path)
        with open(log_path, "ab") as log_file:
            log_file.write(b"partial output\n")

        with closing(self.store._connect()) as connection:
            connection.execute(
                "UPDATE scheduler_workers SET last_heartbeat = ? WHERE port = 8181",
                (time.time() - 120,),
            )
        self.store.heartbeat(8182, 401, stale_seconds=60)
        job = self.store.get_job("lost-with-log")
        self.assertEqual(WORKER_LOST, job["status"])
        self.assertEqual(os.path.getsize(log_path), job["log_end_offset"])

    def test_client_ingress_uses_latest_submission(self):
        self.store.enqueue(queue_item(1, "a", "client-1"), "user-a", 8180)
        self.store.enqueue(queue_item(2, "b", "client-1"), "user-a", 8189)
        self.assertEqual(8189, self.store.client_ingress("client-1"))

    def test_asset_index_records_owner_and_worker(self):
        self.store.upsert_asset(
            "asset-1",
            "user-a",
            "job-1",
            8187,
            {"id": "asset-1", "fullpath": "/mnt/ComfyUI/output/a.mp4"},
        )
        row = self.store.get_asset("asset-1")
        self.assertEqual("user-a", row["owner_id"])
        self.assertEqual(8187, row["worker_port"])

    def test_job_log_offsets_are_recorded_at_claim_and_completion(self):
        log_path = os.path.join(self.temp_dir.name, "6006.log")
        with open(log_path, "wb") as log_file:
            log_file.write(b"startup\n")

        self.store.enqueue(queue_item(1, "job-with-log"), "user-a", 8180)
        self.store.register_worker(6006, 123)
        claimed = self.store.claim(6006, 123, log_file=log_path)
        self.assertEqual("job-with-log", claimed[1])
        running = self.store.get_job("job-with-log")
        self.assertEqual(os.path.abspath(log_path), running["log_file"])
        self.assertEqual(8, running["log_start_offset"])
        self.assertEqual(2, running["log_start_line"])
        self.assertIsNone(running["log_end_offset"])

        with open(log_path, "ab") as log_file:
            log_file.write(b"job output\n")
        self.store.complete(
            "job-with-log", 6006, succeeded=True, log_file=log_path
        )
        completed = self.store.get_job("job-with-log")
        self.assertEqual(19, completed["log_end_offset"])
        self.assertEqual(3, completed["log_end_line"])
        stored = self.store.get_job_log("job-with-log")
        self.assertEqual(b"job output\n", stored["content"])
        self.assertEqual(11, stored["content_bytes"])
        self.assertEqual(0, stored["truncated"])

    def test_completed_job_log_is_stored_without_truncation(self):
        log_path = os.path.join(self.temp_dir.name, "large.log")
        with open(log_path, "wb") as log_file:
            log_file.write(b"startup\n")

        self.store.enqueue(queue_item(1, "large-log"), "user-a", 8180)
        self.store.register_worker(6006, 123)
        self.store.claim(6006, 123, log_file=log_path)
        original = b"api-record\n" * 100000
        with open(log_path, "ab") as log_file:
            log_file.write(original)

        self.store.complete("large-log", 6006, succeeded=True, log_file=log_path)

        stored = self.store.get_job_log("large-log")
        self.assertEqual(original, stored["content"])
        self.assertEqual(len(original), stored["content_bytes"])
        self.assertEqual(0, stored["truncated"])

    def test_api_records_are_stored_in_order_without_body_truncation(self):
        body = b'{"task_id":"task-1","payload":"' + (b"x" * 1100000) + b'"}'
        for status in (201, 200):
            self.store.record_api_call(
                prompt_id="api-job",
                recorded_at=time.time(),
                client="httpx",
                method="POST" if status == 201 else "GET",
                url="https://api.example/tasks",
                request_headers="{}",
                request_body=body,
                response_status=status,
                response_headers='{"content-type":"application/json"}',
                response_body=body,
                error=None,
            )

        records = self.store.get_api_logs("api-job")
        self.assertEqual([201, 200], [record["response_status"] for record in records])
        self.assertEqual(body, records[0]["request_body"])
        self.assertEqual(body, records[1]["response_body"])

    def test_job_log_columns_are_added_to_existing_database(self):
        legacy_database = os.path.join(self.temp_dir.name, "legacy-logs.sqlite3")
        with closing(sqlite3.connect(legacy_database)) as connection:
            connection.executescript(
                """
                CREATE TABLE scheduler_jobs (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    prompt_id TEXT NOT NULL UNIQUE,
                    owner_id TEXT NOT NULL,
                    client_id TEXT,
                    ingress_port INTEGER,
                    worker_port INTEGER,
                    priority REAL NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    concurrency_limit INTEGER NOT NULL,
                    submitted_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    heartbeat_at REAL,
                    error TEXT
                );
                CREATE TABLE scheduler_workers (
                    port INTEGER PRIMARY KEY,
                    pid INTEGER NOT NULL,
                    active_prompt_id TEXT,
                    last_heartbeat REAL NOT NULL
                );
                """
            )

        migrated = SchedulerStore(legacy_database)
        with closing(migrated._connect()) as connection:
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(scheduler_jobs)"
                ).fetchall()
            }
        self.assertTrue(
            {
                "log_file",
                "log_start_offset",
                "log_end_offset",
                "log_start_line",
                "log_end_line",
            }.issubset(columns)
        )

    def test_prompt_classification_uses_configured_gpu_node_types(self):
        store = SchedulerStore(
            self.database,
            gpu_node_types=["UNETLoader", "MiniMaxH3TurboSampler"],
        )
        gpu_item = list(queue_item(1, "gpu"))
        gpu_item[2] = {"1": {"class_type": "UNETLoader"}}
        api_item = list(queue_item(2, "api"))
        api_item[2] = {
            "1": {"class_type": "MiniMax H3 Generate Video"},
            "2": {"class_type": "MiniMax H3 Preview Video"},
        }

        self.assertEqual("gpu", store.classify_item(tuple(gpu_item)))
        self.assertEqual("api", store.classify_item(tuple(api_item)))

    def test_default_config_classifies_upscale_nodes_as_gpu(self):
        config_path = Path(__file__).parents[1] / "config.json"
        configured_types = json.loads(config_path.read_text(encoding="utf-8"))[
            "gpu_node_types"
        ]
        store = SchedulerStore(self.database, gpu_node_types=configured_types)

        for node_type in ("UpscaleModelLoader", "ImageUpscaleWithModel"):
            with self.subTest(node_type=node_type):
                item = list(queue_item(1, node_type))
                item[2] = {"1": {"class_type": node_type}}
                self.assertEqual("gpu", store.classify_item(tuple(item)))

    def test_each_sparkvsr_node_requires_gpu(self):
        config = json.loads((Path(__file__).parents[1] / "config.json").read_text(encoding="utf-8"))
        store = SchedulerStore(self.database, gpu_node_types=config["gpu_node_types"])
        for suffix in ("Model", "KSampler", "PreRefer", "SRModel"):
            with self.subTest(suffix=suffix):
                item = list(queue_item(1, "sparkvsr"))
                item[2] = {"41:26": {"class_type": f"SparkVSR_SM_{suffix}"}}
                self.assertEqual("gpu", store.classify_item(tuple(item)))

    def test_sparkvsr_subgraph_runs_only_on_gpu_workers(self):
        config_path = Path(__file__).parents[1] / "config.json"
        configured_types = json.loads(config_path.read_text(encoding="utf-8"))[
            "gpu_node_types"
        ]
        store = SchedulerStore(self.database, gpu_node_types=configured_types)
        item = list(queue_item(1, "sparkvsr"))
        item[2] = {
            "10": {"class_type": "LoadVideo"},
            "41:26": {"class_type": "SparkVSR_SM_Model"},
            "41:18": {"class_type": "SparkVSR_SM_PreRefer"},
            "41:17": {"class_type": "SparkVSR_SM_KSampler"},
            "13": {"class_type": "SaveVideo"},
        }
        store.enqueue(tuple(item), "user-a", 6006)
        store.register_worker(6012, 101, "api")
        store.register_worker(6008, 102, "gpu")

        self.assertIsNone(store.claim(6012, 101, resource_class="api"))
        claimed = store.claim(6008, 102, resource_class="gpu")
        self.assertEqual("sparkvsr", claimed[1])

    def test_workers_only_claim_jobs_from_their_resource_pool(self):
        store = SchedulerStore(self.database, gpu_node_types=["UNETLoader"])
        gpu_item = list(queue_item(1, "gpu"))
        gpu_item[2] = {"1": {"class_type": "UNETLoader"}}
        store.enqueue(tuple(gpu_item), "user-a", 8180)
        store.enqueue(queue_item(2, "api"), "user-a", 8180)
        store.register_worker(8181, 101, "api")
        store.register_worker(8182, 102, "gpu")

        api_claim = store.claim(8181, 101, "api")
        gpu_claim = store.claim(8182, 102, "gpu")

        self.assertEqual("api", api_claim[1])
        self.assertEqual("gpu", gpu_claim[1])
        self.assertEqual("api", store.get_job("api")["resource_class"])
        self.assertEqual("gpu", store.get_job("gpu")["resource_class"])

    def test_per_user_limits_are_counted_separately_per_resource_pool(self):
        store = SchedulerStore(
            self.database,
            max_concurrent_jobs_per_user=6,
            resource_concurrency_limits={"gpu": 1, "api": 3},
        )
        for index in range(2):
            store.enqueue(
                queue_item(index, f"gpu-{index}"),
                "user-a",
                8180,
                resource_class="gpu",
            )
            store.register_worker(8200 + index, 200 + index, "gpu")
        for index in range(3):
            store.enqueue(
                queue_item(10 + index, f"api-{index}"),
                "user-a",
                8180,
                resource_class="api",
            )
            store.register_worker(8210 + index, 210 + index, "api")

        self.assertIsNotNone(store.claim(8200, 200, "gpu"))
        self.assertIsNone(store.claim(8201, 201, "gpu"))
        self.assertTrue(
            all(store.claim(8210 + index, 210 + index, "api") for index in range(3))
        )

    def test_existing_scheduler_database_is_migrated_in_place(self):
        legacy_database = os.path.join(self.temp_dir.name, "legacy.sqlite3")
        with closing(sqlite3.connect(legacy_database)) as connection:
            connection.executescript(
                """
                CREATE TABLE scheduler_jobs (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    prompt_id TEXT NOT NULL UNIQUE,
                    owner_id TEXT NOT NULL,
                    client_id TEXT,
                    ingress_port INTEGER,
                    worker_port INTEGER,
                    priority REAL NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    concurrency_limit INTEGER NOT NULL,
                    submitted_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    heartbeat_at REAL,
                    error TEXT
                );
                CREATE TABLE scheduler_workers (
                    port INTEGER PRIMARY KEY,
                    pid INTEGER NOT NULL,
                    active_prompt_id TEXT,
                    last_heartbeat REAL NOT NULL
                );
                """
            )
            gpu_item = list(queue_item(1, "legacy-gpu"))
            gpu_item[2] = {"1": {"class_type": "UNETLoader"}}
            connection.execute(
                """
                INSERT INTO scheduler_jobs (
                    prompt_id, owner_id, ingress_port, priority, payload,
                    status, concurrency_limit, submitted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "legacy-gpu",
                    "user-a",
                    8180,
                    1,
                    json.dumps(gpu_item),
                    "queued",
                    6,
                    time.time(),
                ),
            )
            connection.commit()

        migrated = SchedulerStore(
            legacy_database,
            resource_concurrency_limits={"gpu": 1, "api": 3},
            gpu_node_types=["UNETLoader"],
        )
        with closing(migrated._connect()) as connection:
            job_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(scheduler_jobs)"
                ).fetchall()
            }
            worker_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(scheduler_workers)"
                ).fetchall()
            }
        self.assertIn("resource_class", job_columns)
        self.assertIn("resource_class", worker_columns)
        migrated_job = migrated.get_job("legacy-gpu")
        self.assertEqual("gpu", migrated_job["resource_class"])
        self.assertEqual(1, migrated_job["concurrency_limit"])


if __name__ == "__main__":
    unittest.main()
