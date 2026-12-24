"""Exercise concurrent API claims against real, isolated scheduler databases."""
import importlib.util
import os
import tempfile
import threading
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).parents[1] / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scheduler_store = load('scheduler_store', 'utils/scheduler_store.py')
SchedulerStore = scheduler_store.SchedulerStore
drain = load('rolling_restart', 'tools/rolling_restart_idle.py').drain_workers


class DynamicConcurrencyTests(unittest.TestCase):
    ports = range(8180, 8188)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.database = os.path.join(tmp.name, 'queue.db')
        self.store = self.new_store()
        for port in self.ports:
            self.store.register_worker(port, port, 'api')
        self.cpu = self.start_patch(scheduler_store.psutil, 'cpu_percent', 20)
        self.load = self.start_patch(scheduler_store.psutil, 'getloadavg', (0, 0, 0))
        self.memory = self.start_patch(scheduler_store.psutil, 'virtual_memory', SimpleNamespace(available=10 * 2**30))

    def start_patch(self, target, name, value):
        mock = patch.object(target, name, return_value=value)
        self.addCleanup(mock.stop)
        return mock.start()

    def new_store(self, admin=0, **options):
        return SchedulerStore(self.database, admin_concurrency_limit=admin,
                              resource_concurrency_limits={'api': 2, 'gpu': 1},
                              dynamic_concurrency={'enabled': True, **options})

    def enqueue(self, name, count=8, admin=False, resource='api'):
        for n in range(count):
            self.store.enqueue((n, f'{name}-{resource}-{n}', {}, {}, [], {}), name, 8180,
                               concurrency_exempt=admin, resource_class=resource)

    def claim(self, port, store=None):
        return (store or self.store).claim(port, port, 'api')

    def fill(self):
        return Counter(item[-1] for port in self.ports if (item := self.claim(port)))

    def test_cpu_limit_crosses_classes_and_expires_without_editing_quota(self):
        self.store.set_user_limit('a', 4)
        self.enqueue('a', 1, resource='gpu')
        self.store.claim(8180, 8180, 'gpu')
        self.enqueue('a')
        self.enqueue('b', 1)
        self.store.limit_hot_owners({'a': 41, 'b': 40})
        self.assertGreater(self.store.cpu_limit_seconds('a'), 0)
        self.assertEqual(self.store.cpu_limit_seconds('b'), 0)
        self.assertEqual(self.fill(), {'b': 1})
        with closing(self.store._connect()) as db:
            db.execute('UPDATE scheduler_cpu_limits SET expires=0')
        self.assertEqual(self.fill(), {'a': 3})
        self.assertEqual(self.store.user_limits()['a'], 4)

    def test_cpu_aggregation_ignores_new_claims(self):
        sampler = load('cpu', 'utils/owner_cpu.py').OwnerCpuMonitor(self.store)
        a, b, c = ('a', 1), ('a', 2), ('b', 3)
        self.assertFalse(sampler.sample(0, {a: 0, b: 0, c: 0}, 16))
        self.assertEqual(sampler.sample(5, {a: 16, b: 20, c: 32, ('b', 4): 80}, 16), {'a': 45})

    def test_single_owner_and_late_arrival(self):
        self.enqueue('ashui')
        self.assertEqual(self.fill(), {'ashui': 6})
        self.enqueue('bob')
        self.assertEqual(self.fill(), {'bob': 2})
        for port in (8180, 8181):
            self.store.complete(f'ashui-api-{port-8180}', port, True)
            self.assertEqual(self.claim(port)[-1], 'bob')
        self.assertEqual(len(self.store.running_jobs('ashui')), 4)
        self.assertEqual(len(self.store.running_jobs('bob')), 4)

    def test_two_owners(self):
        for user in 'ab':
            self.enqueue(user)
        self.assertEqual(self.fill(), {'a': 4, 'b': 4})

    def test_three_owners(self):
        for user in 'abc':
            self.enqueue(user)
        self.assertEqual(self.fill(), {'a': 3, 'b': 3, 'c': 2})

    def test_four_owners(self):
        for user in 'abcd':
            self.enqueue(user)
        self.assertEqual(self.fill(), dict.fromkeys('abcd', 2))

    def test_racing_connections_cannot_exceed_limit(self):
        self.enqueue('a', 12)
        stores = {port: self.new_store() for port in self.ports}
        barrier = threading.Barrier(8, timeout=10)

        def race(port):
            barrier.wait()
            return self.claim(port, stores[port])

        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = [item[1] for item in pool.map(race, self.ports) if item]
        self.assertEqual(len(ids), 6)
        self.assertEqual(len(set(ids)), 6)

    def test_pressure_only_stops_borrowing(self):
        self.enqueue('a')
        self.assertEqual(self.fill(), {'a': 6})
        self.assertEqual(self.memory.call_count, 1)
        self.store = self.new_store()
        self.memory.return_value.available = 5 * 2**30
        self.enqueue('b')
        self.assertEqual(self.fill(), {'b': 2})
        self.assertEqual(len(self.store.running_jobs('a')), 6)
        self.store.complete('a-api-0', 8180, True)
        self.assertIsNone(self.claim(8180))
        self.memory.return_value.available = 8 * 2**30
        with patch.object(scheduler_store.time, 'monotonic', return_value=self.store.dynamic._next_sample + 1):
            self.assertEqual(self.claim(8180)[-1], 'b')

    def test_cpu_pause_and_resume(self):
        self.enqueue('a')
        self.cpu.return_value = 80
        self.assertEqual(self.fill(), {'a': 2})
        self.cpu.assert_called_once_with(interval=0.1)
        policy = self.store.dynamic
        for cpu, expected in [(75, False), (70, False), (69.9, True), (75, True)]:
            self.cpu.return_value = cpu
            with patch.object(scheduler_store.time, 'monotonic', return_value=policy._next_sample + 1):
                self.assertEqual(policy.healthy(), expected)
        self.assertEqual(self.fill(), {'a': 4})

    def test_invalid_cpu_sample(self):
        self.cpu.return_value = float('nan')
        self.enqueue('a')
        self.assertEqual(self.fill(), {'a': 2})

    def test_custom_cpu_threshold(self):
        self.store = self.new_store(max_cpu_percent=50, resume_cpu_percent=40)
        self.cpu.return_value = 51
        self.enqueue('a')
        self.assertEqual(self.fill(), {'a': 2})

    def test_high_load_average(self):
        self.load.return_value = (os.cpu_count(), 0, 0)
        self.enqueue('a')
        self.assertEqual(self.fill(), {'a': 2})

    def test_unavailable_metrics(self):
        self.memory.side_effect = OSError('unavailable')
        self.enqueue('a')
        self.assertEqual(self.fill(), {'a': 2})

    def test_exclude_stale_draining_gpu_and_quarantined(self):
        with closing(self.store._connect()) as db, db:
            db.execute('UPDATE scheduler_workers SET last_heartbeat=0 WHERE port=8184')
            db.execute("UPDATE scheduler_workers SET quarantine_reason='test' WHERE port=8185")
            db.execute("UPDATE scheduler_workers SET resource_class='gpu' WHERE port=8186")
            db.execute('INSERT INTO scheduler_draining_workers VALUES(8187)')
        self.enqueue('a')
        self.assertEqual([bool(self.claim(port)) for port in range(8180, 8184)], [True, True, False, False])

    def test_waiting_releases_capacity_and_resume_respects_cap(self):
        self.enqueue('a')
        self.assertEqual(self.fill(), {'a': 6})
        self.store.suspend('a-api-0', 8180)
        self.assertEqual(self.claim(8180)[1], 'a-api-6')
        self.assertTrue(self.store.resume('a-api-0', expected_round=1))
        self.assertIsNone(self.claim(8186))
        self.store.complete('a-api-1', 8181, True)
        self.assertEqual(self.claim(8186)[1], 'a-api-0')

    def test_user_override_counts_gpu_too_and_can_be_removed(self):
        self.store.set_user_limit('a', 2)
        self.enqueue('a', resource='gpu')
        self.enqueue('a')
        self.assertTrue(self.store.claim(9000, 9000, 'gpu'))
        self.assertEqual(self.fill(), {'a': 1})
        self.store.set_user_limit('a', None)
        self.assertEqual(self.fill(), {'a': 5})
        self.assertIsNone(self.store.claim(9001, 9001, 'gpu'))

    def test_admin_same_numeric_limit_as_ordinary_user(self):
        self.store = self.new_store(admin=2)
        self.enqueue('admin', admin=True)
        self.assertEqual(self.fill(), {'admin': 2})

    def test_unlimited_admin(self):
        self.enqueue('admin', admin=True)
        self.assertEqual(self.fill(), {'admin': 8})

    def test_disable_preserves_fixed_limits(self):
        self.enqueue('a')
        self.store = self.new_store(enabled=False)
        self.assertEqual(self.fill(), {'a': 2})
        self.memory.assert_not_called()
        self.cpu.assert_not_called()

    def test_custom_limits(self):
        self.store = self.new_store(base_limit=1, burst_limit=4, reserved_workers=1)
        self.enqueue('a')
        self.assertEqual(self.fill(), {'a': 4})

    def test_invalid_settings(self):
        for bad in ({'base_limit': 0}, {'burst_limit': 1}, {'reserved_workers': -1},
                    {'max_cpu_percent': 101}, {'resume_cpu_percent': 80}, {'max_cpu_percent': True},
                    {'enabled': 'false'}, {'max_load_per_cpu': float('nan')}):
            with self.assertRaises(ValueError):
                self.new_store(**bad)

    def test_legacy_queued_rows_keep_original_limit(self):
        self.enqueue('a')
        with closing(self.store._connect()) as db, db:
            db.execute('ALTER TABLE scheduler_jobs DROP COLUMN api_burst_eligible')
        self.store = self.new_store()
        self.assertEqual(self.fill(), {'a': 2})
        self.enqueue('b')
        self.assertEqual(self.fill(), {'b': 6})

    def test_rolling_drain_reduces_capacity_and_blocks_claims(self):
        drain(self.database, [8187], True)
        self.enqueue('a')
        self.assertIsNone(self.claim(8187))
        self.assertEqual(self.fill(), {'a': 5})
        drain(self.database, [8187], False)
        self.assertEqual(self.fill(), {'a': 1})

    def test_real_claim_epoch_and_release(self):
        self.store.register_worker(8180, 8180, 'api', worker_epoch='first')
        self.enqueue('a')
        item, claim_id = self.store.claim(8180, 8180, 'api', worker_epoch='first', with_claim=True)
        self.assertTrue(claim_id)
        self.assertEqual(self.fill_without_8180(), 5)
        self.store.suspend(item[1], 8180, claim_id=claim_id)
        self.assertEqual(self.fill_without_8180(), 1)

    def fill_without_8180(self):
        return sum(self.claim(port) is not None for port in self.ports[1:])
