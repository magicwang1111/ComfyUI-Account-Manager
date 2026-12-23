import importlib.util
import os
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
            store.register_worker(8180, 2)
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

    def test_8180_waits_for_independent_agent_even_without_a_running_workflow(self):
        agents = load('agents', ROOT / 'utils' / 'agent_tasks.py').AgentTaskStore(
            self.database.with_name('agent_tasks.sqlite3'))
        agents.create('user', 'submit', {})
        task = agents.claim()
        self.assertEqual(tool.next_port(self.database, [8180, 8181]), 8181)
        self.assertFalse(tool.stop_idle(self.database, 8180))
        agents.update(task['id'], task['lease'], checkpoint={'text': 'saved'}, state='delivering')
        self.assertFalse(tool.stop_idle(self.database, 8180))
        agents.cancel(task['id'], 'user')
        self.assertTrue(tool.has_running_job(self.database, 8180))
        agents.update(task['id'], task['lease'], state='cancelled')
        self.assertFalse(tool.has_running_job(self.database, 8180))

    def test_only_the_port_being_restarted_stops_claiming(self):
        seen = []

        def restart():
            seen.append(drained(self.database))
            self.store.enqueue((0, 'during', {}, {}, [], {}), 'user', 8181)
            self.assertIsNotNone(self.store.claim(8181, 9181), 'other ports keep serving')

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
        with self.assertRaisesRegex(RuntimeError, 'another owner'):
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
        self.assertIsNotNone(self.store.claim(8180, 9180))
        restarted = []

        with self.assertRaises(RuntimeError):
            self.restart(8180, restart=lambda: restarted.append(1), deadline=time.monotonic())
        self.assertEqual([], restarted)
        self.assertEqual('running', self.store.get_job('busy')['status'])
        self.assertEqual([], drained(self.database))

    def test_an_idle_port_goes_first(self):
        self.store.enqueue((0, 'busy', {}, {}, [], {}), 'user', 8180)
        self.store.claim(8180, 9180)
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


class OperatingRuleTests(unittest.TestCase):
    def at(self, hour):
        return tool.datetime.datetime(2026, 12, 4, hour, 30, tzinfo=tool.BEIJING)

    def test_the_maintenance_window_is_beijing_23_to_07(self):
        self.assertTrue(tool.in_window(self.at(23)))
        self.assertTrue(tool.in_window(self.at(3)))
        self.assertTrue(tool.in_window(self.at(6)))
        self.assertFalse(tool.in_window(self.at(7)))
        self.assertFalse(tool.in_window(self.at(15)))
        utc_afternoon = tool.datetime.datetime(2026, 12, 4, 9, 50, tzinfo=tool.datetime.timezone.utc)
        self.assertFalse(tool.in_window(utc_afternoon), "17:50 Beijing is business hours")

    def limits(self):
        return {"min_mem_available": 6 * 2**30, "max_load_per_cpu": 0.85, "max_io_pressure": 30}

    def test_machine_pressure_stops_the_rollout(self):
        healthy = {"mem_available": 20 * 2**30, "load_per_cpu": 0.3, "io_pressure_avg10": 2.0}
        tool.check_pressure(self.limits(), read=lambda: healthy)
        for change in ({"mem_available": 2 * 2**30}, {"load_per_cpu": 1.4}, {"io_pressure_avg10": 60.0}):
            with self.subTest(change=change):
                with self.assertRaises(tool.UnsafeToContinue):
                    tool.check_pressure(self.limits(), read=lambda: dict(healthy, **change))

    def test_pressure_is_read_from_proc(self):
        with tempfile.TemporaryDirectory() as root:
            proc = Path(root)
            (proc / "pressure").mkdir()
            (proc / "meminfo").write_text("MemTotal: 1 kB\nMemAvailable:   2048 kB\n")
            (proc / "loadavg").write_text("4.00 3.00 2.00 1/100 1\n")
            (proc / "pressure" / "io").write_text("some avg10=12.50 avg60=1.00 avg300=0.10 total=1\n")
            pressure = tool.read_pressure(proc)
        self.assertEqual(2048 * 1024, pressure["mem_available"])
        self.assertEqual(12.5, pressure["io_pressure_avg10"])

    def test_health_needs_login_and_an_authenticated_api_answer(self):
        class Context:
            def __init__(self, status):
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def make(answers):
            def open_(url, timeout):
                status = answers[url.split(":8180", 1)[1]]
                if status >= 400:
                    raise tool.urllib.error.HTTPError(url, status, "x", {}, None)
                return Context(status)
            return open_

        self.assertTrue(tool.http_health(8180, opener=make({"/login": 200, "/api/jobs?limit=1": 401}))[0])
        self.assertFalse(tool.http_health(8180, opener=make({"/login": 200, "/api/jobs?limit=1": 502}))[0])
        self.assertFalse(tool.http_health(8180, opener=make({"/login": 503, "/api/jobs?limit=1": 401}))[0])

    def test_loopback_connections_do_not_count_as_users(self):
        output = ("0 0 172.16.4.220:8180 172.100.62.224:5000\n"
                  "0 0 172.16.4.220:8180 127.0.0.1:41000\n"
                  "0 0 172.16.4.220:8180 172.100.19.80:6000\n")
        run = lambda *a, **k: types.SimpleNamespace(stdout=output)
        self.assertEqual(2, tool.established_connections(8180, run=run))

    def test_connections_get_a_grace_period_to_drain(self):
        counts = iter([5, 3, 0])
        clock = iter(range(0, 1000, 5))
        left = tool.wait_for_connections(8180, 60, count=lambda port: next(counts),
                                         sleep=lambda s: None, clock=lambda: next(clock))
        self.assertEqual(0, left)
        stuck = tool.wait_for_connections(8180, 10, count=lambda port: 4,
                                          sleep=lambda s: None, clock=iter(range(0, 1000, 5)).__next__)
        self.assertEqual(4, stuck, "long-lived websockets do not block forever")

    def test_listener_and_imports_alone_do_not_finish_startup(self):
        from pathlib import Path
        from unittest.mock import patch, MagicMock
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'test.sqlite3'
            Scheduler(str(db)).register_worker(8180, 1)
            logs = Path(tmp) / '8180'
            logs.mkdir()
            (logs / 'startup.log').write_text(
                'seconds: /mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager\\n'
                'seconds: /mnt/ComfyUI/custom_nodes/ComfyUI-Wan3.0-API')
            with patch.object(tool.socket, 'create_connection', return_value=MagicMock()), patch.object(
                    tool, 'http_health', side_effect=[(False, 'TimeoutError'), (True, 'ok')]):
                self.assertFalse(tool.ready(db, 8180, 0, Path(tmp)))
                self.assertTrue(tool.ready(db, 8180, 0, Path(tmp)))

    def test_a_restarted_instance_that_degrades_stops_the_rollout(self):
        database = tempfile.mkdtemp() + '/s.sqlite3'
        store = Scheduler(database)
        store.register_worker(8180, 1)
        answers = iter([(True, "ok"), (False, "/api/jobs?limit=1: HTTP 502")])
        clock = iter(range(0, 1000, 10))
        with self.assertRaisesRegex(tool.UnsafeToContinue, "unhealthy after restart"):
            tool.stabilise(database, 8180, 60, health=lambda port: next(answers),
                           sleep=lambda s: None, clock=lambda: next(clock))

    def test_another_unhealthy_instance_stops_the_rollout(self):
        database = tempfile.mkdtemp() + '/s.sqlite3'
        store = Scheduler(database)
        for port in (8181, 8182):
            store.register_worker(port, 1)
        health = lambda port: (port != 8182, "timeout")
        with self.assertRaisesRegex(tool.UnsafeToContinue, "8182"):
            tool.check_others(database, [8181, 8182], health=health)

    def test_the_command_refuses_without_approval_or_outside_the_window(self):
        script = str(ROOT / 'tools' / 'rolling_restart_idle.py')
        with tempfile.TemporaryDirectory() as root:
            Scheduler(str(Path(root) / 'scheduler.sqlite3'))
            import subprocess
            import sys
            environment = dict(os.environ, COMFYUI_OPS_LOCK=str(Path(root) / 'test-maintenance.lock'))
            missing = subprocess.run([sys.executable, script, '8180', '--root', root],
                                     capture_output=True, text=True, env=environment)
            self.assertNotEqual(0, missing.returncode)
            self.assertIn('--approved-by', missing.stderr)
            if not tool.in_window():
                outside = subprocess.run([sys.executable, script, '8180', '--root', root, '--approved-by', 'x'],
                                         capture_output=True, text=True, env=environment)
                self.assertNotEqual(0, outside.returncode)
                self.assertIn('maintenance window', outside.stderr + outside.stdout)


if __name__ == '__main__':
    unittest.main()
