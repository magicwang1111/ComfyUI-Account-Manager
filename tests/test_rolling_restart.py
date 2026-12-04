import importlib.util
import sqlite3
import tempfile
import time
import types
from contextlib import closing
import unittest
from pathlib import Path

ROOT = Path(__file__).parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


Scheduler = load('scheduler_store', ROOT / 'utils' / 'scheduler_store.py').SchedulerStore
tool = load('rolling_restart', ROOT / 'tools' / 'rolling_restart_idle.py')
drain = tool.drain_workers


def drained(database):
    with closing(sqlite3.connect(database)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduler_draining_workers'").fetchone():
            return []  # never paused anything
        return sorted(row[0] for row in db.execute('SELECT port FROM scheduler_draining_workers'))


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


class RollingRestartTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / 'scheduler.sqlite3'
        self.store = Scheduler(self.database)
        for port in (8180, 8181, 8182):
            self.store.register_worker(port, 1000 + port)

    def restart(self, port, restart=None, is_ready=lambda since: True, deadline=None):
        return tool.restart_one(self.database, port, Path(self.temp.name),
                                deadline or time.monotonic() + 30, pid=4242,
                                restart=restart or (lambda: None), is_ready=is_ready)

    def test_only_the_port_being_restarted_stops_claiming(self):
        seen = []

        def restart():
            seen.append(drained(self.database))
            self.store.enqueue((0, 'during', {}, {}, [], {}), 'user', 8181)
            self.assertIsNotNone(self.store.claim(8181, 2181), 'other ports keep serving')

        self.restart(8180, restart=restart)

        self.assertEqual([[8180]], seen)
        self.assertEqual([], drained(self.database))

    def test_a_failed_restart_releases_the_pause(self):
        def broken():
            raise RuntimeError('restart failed')

        with self.assertRaises(RuntimeError):
            self.restart(8180, restart=broken)
        self.assertEqual([], drained(self.database))

    def test_a_worker_that_never_becomes_ready_releases_the_pause(self):
        def never(since):
            raise RuntimeError('import failed')

        with self.assertRaises(RuntimeError):
            self.restart(8180, is_ready=never)
        self.assertEqual([], drained(self.database))

    def test_a_signal_during_the_restart_releases_the_pause(self):
        def interrupted():
            tool._raise_on_signal(15, None)

        with self.assertRaises(SystemExit):
            self.restart(8180, restart=interrupted)
        self.assertEqual([], drained(self.database))

    def test_a_pause_set_by_an_operator_is_left_in_place(self):
        drain(self.database, [8181], True)
        self.restart(8181)
        self.assertEqual([8181], drained(self.database))

    def test_a_killed_run_is_recovered_on_the_next_start(self):
        tool.claim_drain(self.database, 8180, 999999)
        tool.claim_drain(self.database, 8181, 4242)
        drain(self.database, [8182], True)  # operator pause, no claim

        released = tool.recover_stale_drains(self.database, alive=lambda pid: pid == 4242)

        self.assertEqual([8180], released)
        self.assertEqual([8181, 8182], drained(self.database))

    def test_waiting_for_a_busy_port_times_out_without_interrupting_it(self):
        self.store.enqueue((0, 'busy', {}, {}, [], {}), 'user', 8180)
        self.assertIsNotNone(self.store.claim(8180, 1180))
        restarted = []

        with self.assertRaises(RuntimeError):
            self.restart(8180, restart=lambda: restarted.append(1), deadline=time.monotonic())
        self.assertEqual([], restarted)
        self.assertEqual('running', self.store.get_job('busy')['status'])
        self.assertEqual([], drained(self.database))

    def test_an_idle_port_goes_first(self):
        self.store.enqueue((0, 'busy', {}, {}, [], {}), 'user', 8180)
        self.store.claim(8180, 1180)
        self.assertEqual(8181, tool.next_port(self.database, [8180, 8181]))

    def test_a_wrong_checkout_aborts_before_anything_is_paused(self):
        with self.assertRaises(SystemExit):
            tool.check_commit(ROOT, '0000000')
        self.assertEqual([], drained(self.database))


class PreflightTests(unittest.TestCase):
    def outcome(self, code, text):
        return lambda *a, **k: types.SimpleNamespace(returncode=code, stdout='', stderr=text)

    def test_passing_modules_allow_the_restart(self):
        tool.run_preflight(ROOT, modules=('a', 'b'), run=self.outcome(0, 'Ran 3 tests in 1s\n\nOK\n'))

    def test_a_failing_module_stops_before_anything_is_paused(self):
        with self.assertRaisesRegex(SystemExit, 'Preflight a failed'):
            tool.run_preflight(ROOT, modules=('a',), run=self.outcome(1, 'Ran 3 tests\n\nFAILED (errors=1)\n'))

    def test_a_skipped_module_counts_as_a_failure(self):
        with self.assertRaises(SystemExit):
            tool.run_preflight(ROOT, modules=('a',), run=self.outcome(0, 'Ran 4 tests\n\nOK (skipped=4)\n'))

    def test_a_module_that_ran_nothing_counts_as_a_failure(self):
        with self.assertRaises(SystemExit):
            tool.run_preflight(ROOT, modules=('a',), run=self.outcome(0, 'Ran 0 tests in 0s\n\nOK\n'))

    def test_every_preflight_module_exists(self):
        for module in tool.PREFLIGHT_MODULES:
            self.assertTrue((ROOT / 'tests' / f'{module}.py').is_file(), module)


if __name__ == '__main__':
    unittest.main()
