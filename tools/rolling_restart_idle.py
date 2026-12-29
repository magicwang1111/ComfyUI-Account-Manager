"""Restart production CPU workers one at a time, under the operating rules.

Rules (docs/production-operations.md):
- only inside the maintenance window, Beijing 23:00-07:00, and only with
  ``--approved-by`` naming who approved this run;
- one instance at a time: pause it, wait until it has no running job and its
  user connections have drained (or a grace period passed), restart it, check
  real health, keep watching it for a stabilisation period, then move on;
- before every instance, and while one is restarting, check machine pressure
  (MemAvailable, load, I/O wait) and the health of every other port; on any
  problem stop and leave the rest untouched.

Only the port being restarted stops claiming jobs; the others keep serving.
A pause this run set is released on every exit path, and one left by a
killed run is released at the next start (or with --recover).
"""

import argparse
import datetime
import json
import os
import urllib.error
import urllib.request
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def operation_lock(path=None):
    """One host-wide lock for manual rollout, daily maintenance and watchdog."""
    import fcntl
    path = Path(path or os.getenv('COMFYUI_OPS_LOCK', '/run/lock/comfyui-resource-ops.lock'))
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Another ComfyUI maintenance/recovery operation holds the lock')
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def drain_workers(database, ports, enabled):
    with closing(sqlite3.connect(database, timeout=15)) as db, db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS scheduler_draining_workers (port INTEGER PRIMARY KEY);
            CREATE TRIGGER IF NOT EXISTS scheduler_drain_claim
            BEFORE UPDATE OF status ON scheduler_jobs
            WHEN OLD.status='queued' AND NEW.status='running'
              AND NEW.worker_port IN (SELECT port FROM scheduler_draining_workers)
            BEGIN SELECT RAISE(IGNORE); END;
        ''')
        if enabled:
            db.executemany('INSERT OR IGNORE INTO scheduler_draining_workers VALUES (?)', [(p,) for p in ports])
        else:
            db.executemany('DELETE FROM scheduler_draining_workers WHERE port=?', [(p,) for p in ports])


def quarantined(db, port):
    columns = {row[1] for row in db.execute("PRAGMA table_info(scheduler_workers)")}
    return "quarantine_reason" in columns and bool(db.execute(
        "SELECT 1 FROM scheduler_workers WHERE port=? AND quarantine_reason IS NOT NULL",
        (port,)).fetchone())


def attach_agents(db, database, port):
    if port != 8180:
        return False
    root = Path(database).parent
    config = root / 'config.json'
    settings = json.loads(config.read_text(encoding='utf-8')) if config.exists() else {}
    path = root / settings.get('agent_tasks_db', 'agent_tasks.sqlite3')
    if not path.exists():
        if config.exists():
            raise RuntimeError('Cannot verify Agent leases before restarting 8180')
        return False
    db.execute('ATTACH DATABASE ? AS agents', (str(path),))
    return True


def agent_busy(db):
    return bool(db.execute("SELECT 1 FROM agents.agent_tasks WHERE lease IS NOT NULL "
                           "OR state IN ('running','delivering','cancel_requested') LIMIT 1").fetchone())


def stop_idle(database, port, expected_pid=None):
    with closing(sqlite3.connect(database, timeout=15, isolation_level=None)) as db:
        check_agents = attach_agents(db, database, port)
        # Lock the attached Agent queue as well until the old ingress exits.
        db.execute('BEGIN IMMEDIATE')
        try:
            if check_agents and agent_busy(db):
                return False
            if db.execute("SELECT 1 FROM scheduler_jobs WHERE status='running' AND worker_port=?",
                          (port,)).fetchone():
                return False
            if quarantined(db, port):
                return False
            worker = db.execute('SELECT pid FROM scheduler_workers WHERE port=?', (port,)).fetchone()
            if worker:
                pid = worker[0]
                if expected_pid is not None and pid != expected_pid:
                    raise RuntimeError(f'Worker identity changed on port {port}; nothing stopped')
                process = Path('/proc') / str(pid)
                if process.exists():
                    args = (process / 'cmdline').read_bytes().decode().split('\0')
                    if 'main.py' not in args or '--port' not in args or args[args.index('--port') + 1] != str(port):
                        raise RuntimeError(f'Unexpected worker process on port {port}')
                    # Claims are blocked until the old process has exited.
                    if __package__:
                        from .managed_worker import stop
                    else:
                        from managed_worker import stop
                    stop(port, '127.0.0.1', Path(__file__).resolve().parents[3], pid)
                    deadline = time.monotonic() + 10
                    while process.exists() and time.monotonic() < deadline:
                        time.sleep(0.1)
                    if process.exists():
                        raise RuntimeError(f'Idle worker {pid} did not exit')
            return True
        finally:
            db.execute('ROLLBACK')


def ready(database, port, since, logs):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=2):
            pass
    except OSError:
        return False
    with closing(sqlite3.connect(database, timeout=15)) as db:
        if quarantined(db, port):
            return False
        row = db.execute('SELECT last_heartbeat FROM scheduler_workers WHERE port=?', (port,)).fetchone()
    if not row or row[0] < since:
        return False
    files = [p for p in (logs / str(port)).glob('*.log') if p.stat().st_mtime >= since]
    if not files:
        return False
    content = max(files, key=lambda p: p.stat().st_mtime).read_text(errors='replace')
    for plugin in ('ComfyUI-Account-Manager', 'ComfyUI-Wan3.0-API'):
        if f'(IMPORT FAILED): /mnt/ComfyUI/custom_nodes/{plugin}' in content:
            raise RuntimeError(f'{plugin} import failed on {port}')
        if f'seconds: /mnt/ComfyUI/custom_nodes/{plugin}' not in content:
            return False
    # A listening socket can precede a responsive aiohttp loop. Keep the
    # existing startup deadline and require both routes before stabilisation.
    ok, detail = http_health(port)
    if not ok:
        print(f"{port}: HTTP startup check pending ({detail})", flush=True)
    return ok


def _claims_table(db):
    db.execute('CREATE TABLE IF NOT EXISTS scheduler_drain_claims '
               '(port INTEGER PRIMARY KEY, pid INTEGER NOT NULL, started_at REAL NOT NULL)')


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def claim_drain(database, port, pid):
    """Pause claims on one port for this run. False if it was paused by someone else.

    A pause this run did not set (an operator's, or another live run's) is
    left exactly as it is, before and after the restart.
    """
    drain_workers(database, [], True)  # make sure the table and trigger exist
    with closing(sqlite3.connect(database, timeout=15, isolation_level=None)) as db:
        _claims_table(db)
        db.execute('BEGIN IMMEDIATE')
        try:
            drained = db.execute('SELECT 1 FROM scheduler_draining_workers WHERE port=?', (port,)).fetchone()
            claim = db.execute('SELECT pid FROM scheduler_drain_claims WHERE port=?', (port,)).fetchone()
            if drained and not (claim and claim[0] == pid):
                db.execute('ROLLBACK')
                return False
            db.execute('INSERT OR IGNORE INTO scheduler_draining_workers VALUES (?)', (port,))
            db.execute('INSERT OR REPLACE INTO scheduler_drain_claims VALUES (?, ?, ?)', (port, pid, time.time()))
            db.execute('COMMIT')
            return True
        except Exception:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise


def release_drain(database, port, pid):
    """Undo only a pause this run set."""
    with closing(sqlite3.connect(database, timeout=15, isolation_level=None)) as db:
        _claims_table(db)
        db.execute('BEGIN IMMEDIATE')
        try:
            if db.execute('SELECT 1 FROM scheduler_drain_claims WHERE port=? AND pid=?', (port, pid)).fetchone():
                db.execute('DELETE FROM scheduler_draining_workers WHERE port=?', (port,))
                db.execute('DELETE FROM scheduler_drain_claims WHERE port=?', (port,))
            db.execute('COMMIT')
        except Exception:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise


def recover_stale_drains(database, alive=_alive):
    """Release pauses left by a run that was killed (SIGKILL cannot run cleanup)."""
    drain_workers(database, [], True)
    released = []
    with closing(sqlite3.connect(database, timeout=15, isolation_level=None)) as db:
        _claims_table(db)
        db.execute('BEGIN IMMEDIATE')
        try:
            for port, pid in db.execute('SELECT port, pid FROM scheduler_drain_claims').fetchall():
                if not alive(pid):
                    db.execute('DELETE FROM scheduler_draining_workers WHERE port=?', (port,))
                    db.execute('DELETE FROM scheduler_drain_claims WHERE port=?', (port,))
                    released.append(port)
            db.execute('COMMIT')
        except Exception:
            if db.in_transaction:
                db.execute('ROLLBACK')
            raise
    return released


def has_running_job(database, port):
    with closing(sqlite3.connect(database, timeout=15)) as db:
        if attach_agents(db, database, port) and agent_busy(db):
            return True
        return bool(db.execute("SELECT 1 FROM scheduler_jobs WHERE status='running' AND worker_port=?",
                               (port,)).fetchone())


def check_commit(root, expected):
    """Refuse to start unless the checkout on disk is the commit being deployed."""
    head = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'], check=True,
                          capture_output=True, text=True).stdout.strip()
    if not head.startswith(expected):
        raise SystemExit(f'Checkout is {head[:12]}, expected {expected}; nothing was paused or restarted')
    return head


def next_port(database, pending):
    """Prefer a port that is idle now, so one long job does not hold up the rest."""
    for port in pending:
        if not has_running_job(database, port):
            return port
    return pending[0]


def restart_one(database, port, root, deadline, pid, restart=None, is_ready=None,
                connection_grace=0, wait_connections=None):
    """Pause one port, wait for it to go idle, restart it, then release it.

    Every other port keeps claiming jobs throughout. The pause is released on
    every exit path that can run Python code; a SIGKILL leaves a claim row that
    ``recover_stale_drains`` releases on the next run.
    """
    restart = restart or (lambda: subprocess.run(
        ['bash', str(root / 'deploy-cpu-manage.sh'), 'restart', str(port)], check=True))
    is_ready = is_ready or (lambda since: ready(database, port, since, root / 'logs' / 'instances'))
    ours = claim_drain(database, port, pid)
    try:
        if not ours:
            raise RuntimeError(f'{port}: already paused by another owner; skipped')
        if connection_grace:
            left = (wait_connections or wait_for_connections)(port, connection_grace)
            print(f'{port}: user connections after {connection_grace}s grace: {left}', flush=True)
        while True:
            since = time.time()
            if stop_idle(database, port):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(f'Timed out waiting for the running job on {port}; nothing was interrupted')
            print(f'{port}: waiting for running work or Agent lease', flush=True)
            time.sleep(5)
        print(f'{port}: idle worker stopped; starting committed code', flush=True)
        restart()
        ready_deadline = time.monotonic() + 180
        while not is_ready(since):
            if time.monotonic() >= ready_deadline:
                raise RuntimeError(f'Worker {port} did not become ready')
            time.sleep(2)
        print(f'{port}: ready, both plugins loaded', flush=True)
    finally:
        if ours:
            release_drain(database, port, pid)
        else:
            print(f'{port}: was already paused before this run; left paused', flush=True)


# Paid-call and delivery paths that must pass on the target server before any
# worker is paused. Each module runs in its own interpreter: several install
# module stubs that would leak into the others.
PREFLIGHT_MODULES = (
    'test_wan_end_to_end',
    'test_worker_probe',
    'test_worker_recovery',
    'test_resource_operations',
    'test_submission_faults',
    'test_wan_workflow',
    'test_wan_adapter',
    'test_cloud_calls',
    'test_cloud_archive',
    'test_delivery_retry',
    'test_real_video_retry',
    'test_api_log_dedupe',
    'test_api_log_retention',
    'test_checkpoint_registry',
    'test_checkpoint_storage',
    'test_agent_tasks',
    'test_agent_workflow',
    'test_rolling_restart',
)


def run_preflight(root, python=sys.executable, modules=PREFLIGHT_MODULES, run=subprocess.run):
    """Run the critical tests against the checkout about to be started."""
    for module in modules:
        result = run([python, '-m', 'unittest', f'tests.{module}'], cwd=str(root),
                     capture_output=True, text=True, timeout=900)
        output = (result.stdout or '') + (result.stderr or '')
        lines = [line for line in output.splitlines() if line.strip()]
        summary = next((line for line in reversed(lines) if line.startswith('Ran ')), 'Ran 0 tests')
        verdict = lines[-1] if lines else ''
        # A skipped preflight test usually means a plugin or dependency is
        # missing on this server, which is exactly what it exists to catch.
        if result.returncode != 0 or summary.startswith('Ran 0 ') or 'skipped' in verdict:
            tail = '\n'.join(output.splitlines()[-25:])
            raise SystemExit(f'Preflight {module} failed; nothing was paused or restarted\n{tail}')
        print(f'preflight {module}: {summary}', flush=True)


# -- operating rules ---------------------------------------------------------------

BEIJING = datetime.timezone(datetime.timedelta(hours=8))
WINDOW = (23, 7)  # Beijing hours: from 23:00 to 07:00


class UnsafeToContinue(RuntimeError):
    """Stop restarting: the machine or the service is not healthy enough."""


def in_window(now=None, window=WINDOW):
    hour = (now or datetime.datetime.now(BEIJING)).astimezone(BEIJING).hour
    start, end = window
    return hour >= start or hour < end


def read_pressure(proc=Path("/proc")):
    """MemAvailable (bytes), 1-minute load per CPU, and I/O wait share since boot sample."""
    meminfo = (proc / "meminfo").read_text()
    available = int(next(l for l in meminfo.splitlines() if l.startswith("MemAvailable:")).split()[1]) * 1024
    load = float((proc / "loadavg").read_text().split()[0]) / max(1, os.cpu_count() or 1)
    iowait = None
    try:
        some = (proc / "pressure" / "io").read_text().splitlines()[0]
        iowait = float(some.split("avg10=")[1].split()[0])  # % of time some task waited on I/O
    except (OSError, IndexError, ValueError):
        pass
    return {"mem_available": available, "load_per_cpu": load, "io_pressure_avg10": iowait}


def check_pressure(limits, read=read_pressure):
    pressure = read()
    problems = []
    if pressure["mem_available"] < limits["min_mem_available"]:
        problems.append(f"MemAvailable {pressure['mem_available'] / 2**30:.1f} GiB")
    if pressure["load_per_cpu"] > limits["max_load_per_cpu"]:
        problems.append(f"load per CPU {pressure['load_per_cpu']:.2f}")
    if pressure["io_pressure_avg10"] is not None and pressure["io_pressure_avg10"] > limits["max_io_pressure"]:
        problems.append(f"I/O pressure {pressure['io_pressure_avg10']:.0f}%")
    if problems:
        raise UnsafeToContinue("machine under pressure: " + ", ".join(problems))
    return pressure


def http_health(port, timeout=5, opener=urllib.request.urlopen):
    """The instance answers its login page and the queue API within ``timeout``.

    /login needs no session; /api/jobs must answer 401 (auth works) or 200,
    never 5xx or a timeout, which is what users see as "service down".
    """
    started = time.monotonic()
    checks = (("/login", (200,)), ("/api/jobs?limit=1", (200, 401)))
    if os.getenv('AM_INGRESS') or Path('/etc/comfy-https/ingress.json').is_file():
        checks = (("/am/ready", (200,)),)
    for path, ok in checks:
        try:
            with opener(f"http://127.0.0.1:{port}{path}", timeout=timeout) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
        except OSError as error:
            return False, f"{path}: {type(error).__name__}"
        if status not in ok:
            return False, f"{path}: HTTP {status}"
    elapsed = time.monotonic() - started
    if elapsed > timeout:
        return False, f"slow: {elapsed:.1f}s"
    return True, f"{elapsed:.2f}s"


def heartbeat_fresh(database, port, max_age=30):
    with closing(sqlite3.connect(database, timeout=15)) as db:
        if quarantined(db, port):
            return False
        row = db.execute("SELECT last_heartbeat FROM scheduler_workers WHERE port=?", (port,)).fetchone()
    return bool(row and time.time() - row[0] <= max_age)


def established_connections(port, run=subprocess.run):
    """Established TCP connections to the instance port, excluding loopback."""
    try:
        result = run(["ss", "-Htn", "state", "established", f"( sport = :{port} )"],
                     capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    peers = [line.split()[-1] for line in result.stdout.splitlines() if line.strip()]
    return sum(1 for peer in peers if not peer.startswith(("127.", "[::1]")))


def wait_for_connections(port, grace, count=established_connections, sleep=time.sleep, clock=time.monotonic):
    """Let user connections to a paused port drain, up to ``grace`` seconds.

    New jobs already go elsewhere; this gives open pages time to finish an
    upload or download before the process exits. Returns the count left.
    """
    end = clock() + grace
    left = count(port)
    while left and clock() < end:
        sleep(5)
        left = count(port)
    return left


def check_others(database, ports, health=http_health):
    """Every other instance must stay healthy while one restarts."""
    bad = []
    for port in ports:
        ok, detail = health(port)
        if not ok or not heartbeat_fresh(database, port):
            bad.append(f"{port} ({detail if not ok else 'stale heartbeat'})")
    if bad:
        raise UnsafeToContinue("other instances unhealthy: " + ", ".join(bad))


def stabilise(database, port, seconds, health=http_health, sleep=time.sleep, clock=time.monotonic):
    """Watch the restarted instance; any failed check stops the rollout."""
    end = clock() + seconds
    while clock() < end:
        ok, detail = health(port)
        if not ok:
            raise UnsafeToContinue(f"{port} unhealthy after restart: {detail}")
        if not heartbeat_fresh(database, port):
            raise UnsafeToContinue(f"{port} stopped heartbeating after restart")
        sleep(10)


def _raise_on_signal(signum, frame):
    raise SystemExit(f'Stopped by signal {signum}; releasing the pause this run set')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ports', nargs='*', type=int)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--timeout', type=int, default=3600)
    parser.add_argument('--expect-commit', help='abort before pausing anything unless HEAD starts with this')
    parser.add_argument('--recover', action='store_true', help='only release pauses left by a killed run')
    parser.add_argument('--dry-run', action='store_true', help='read-only plan; no drain recovery or preflight writes')
    parser.add_argument('--skip-preflight', action='store_true',
                        help='restart without running the critical tests first (emergencies only)')
    parser.add_argument('--approved-by', help='who approved this production restart (required)')
    parser.add_argument('--outside-window', action='store_true',
                        help='allow a restart outside Beijing 23:00-07:00; needs --approved-by as well')
    parser.add_argument('--stabilise-seconds', type=int, default=300)
    parser.add_argument('--connection-grace', type=int, default=120)
    parser.add_argument('--min-mem-gib', type=float, default=6.0)
    parser.add_argument('--max-load-per-cpu', type=float, default=0.85)
    parser.add_argument('--max-io-pressure', type=float, default=30.0)
    parser.add_argument('--report', type=Path, help='append one JSON line per step here')
    args = parser.parse_args()
    if any(port not in range(8180, 8188) for port in args.ports):
        parser.error('CPU worker ports must be 8180..8187')
    if not args.ports and not args.recover:
        parser.error('give the ports to restart, or --recover')
    database = args.root / 'scheduler.sqlite3'
    if args.dry_run:
        print(json.dumps({'dry_run': True, 'ports': args.ports, 'in_window': in_window(),
                          'approval_present': bool(args.approved_by)}))
        return
    if args.recover:
        if not args.approved_by:
            parser.error('--recover requires --approved-by')
        print(recover_stale_drains(database))
        return
    if not args.approved_by:
        parser.error('production restarts need --approved-by <name> (see docs/production-operations.md)')
    if not in_window() and not args.outside_window:
        raise SystemExit('Outside the maintenance window (Beijing 23:00-07:00); nothing was paused or restarted')
    if args.expect_commit:
        print(f'Deploying {check_commit(args.root, args.expect_commit)[:12]}', flush=True)
    released = recover_stale_drains(database)
    if released:
        print(f'Released stale drain claims: {released}', flush=True)
    if args.skip_preflight:
        print('Preflight skipped on request', flush=True)
    else:
        run_preflight(args.root)
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, _raise_on_signal)
    deadline = time.monotonic() + args.timeout
    pending = list(args.ports)
    pid = os.getpid()
    limits = {"min_mem_available": args.min_mem_gib * 2**30, "max_load_per_cpu": args.max_load_per_cpu,
              "max_io_pressure": args.max_io_pressure}
    every = list(range(8180, 8188))

    def report(**event):
        event["at"] = time.time()
        print(json.dumps(event, ensure_ascii=False), flush=True)
        if args.report:
            with open(args.report, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")

    report(step="start", ports=pending, approved_by=args.approved_by, in_window=in_window())
    try:
        while pending:
            if not in_window() and not args.outside_window:
                raise UnsafeToContinue("maintenance window ended")
            port = next_port(database, pending)
            others = [p for p in every if p != port]
            report(step="precheck", port=port, pressure=check_pressure(limits),
                   connections=established_connections(port))
            check_others(database, others)
            restart_one(database, port, args.root, deadline, pid, connection_grace=args.connection_grace)
            check_pressure(limits)
            stabilise(database, port, args.stabilise_seconds)
            check_others(database, others)
            report(step="done", port=port)
            pending.remove(port)
    except UnsafeToContinue as error:
        report(step="stopped", reason=str(error), not_restarted=pending)
        raise SystemExit(f"Stopped: {error}. Not restarted: {pending}")
    report(step="finished")


if __name__ == '__main__':
    # Dry-run stays usable without permission to create the production lock file.
    if '--dry-run' in sys.argv or os.name != 'posix':
        main()
    else:
        with operation_lock():
            main()
