"""Restart CPU workers one at a time, each only once it owns no running job.

Only the port being restarted stops claiming jobs; the others keep serving.
A pause this run set is released on every exit path, and one left by a
killed run is released at the next start (or with --recover).
"""

import argparse
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path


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


def stop_idle(database, port):
    with closing(sqlite3.connect(database, timeout=15, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            if db.execute("SELECT 1 FROM scheduler_jobs WHERE status='running' AND worker_port=?",
                          (port,)).fetchone():
                return False
            worker = db.execute('SELECT pid FROM scheduler_workers WHERE port=?', (port,)).fetchone()
            if worker:
                pid = worker[0]
                process = Path('/proc') / str(pid)
                if process.exists():
                    args = (process / 'cmdline').read_bytes().decode().split('\0')
                    if 'main.py' not in args or '--port' not in args or args[args.index('--port') + 1] != str(port):
                        raise RuntimeError(f'Unexpected worker process on port {port}')
                    # Claims are blocked until the old process has exited.
                    os.kill(pid, signal.SIGTERM)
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
    return True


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


def restart_one(database, port, root, deadline, pid, restart=None, is_ready=None):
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
        while True:
            since = time.time()
            if stop_idle(database, port):
                break
            if time.monotonic() >= deadline:
                raise RuntimeError(f'Timed out waiting for the running job on {port}; nothing was interrupted')
            print(f'{port}: waiting for its running job', flush=True)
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
    'test_submission_faults',
    'test_wan_workflow',
    'test_wan_adapter',
    'test_cloud_calls',
    'test_delivery_retry',
    'test_real_video_retry',
    'test_api_log_dedupe',
    'test_api_log_retention',
    'test_checkpoint_registry',
    'test_checkpoint_storage',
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


def _raise_on_signal(signum, frame):
    raise SystemExit(f'Stopped by signal {signum}; releasing the pause this run set')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ports', nargs='*', type=int)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--timeout', type=int, default=3600)
    parser.add_argument('--expect-commit', help='abort before pausing anything unless HEAD starts with this')
    parser.add_argument('--recover', action='store_true', help='only release pauses left by a killed run')
    parser.add_argument('--skip-preflight', action='store_true',
                        help='restart without running the critical tests first (emergencies only)')
    args = parser.parse_args()
    if any(port not in range(8180, 8188) for port in args.ports):
        parser.error('CPU worker ports must be 8180..8187')
    if not args.ports and not args.recover:
        parser.error('give the ports to restart, or --recover')
    database = args.root / 'scheduler.sqlite3'
    released = recover_stale_drains(database)
    if released:
        print(f'Released pauses left by a killed run: {released}', flush=True)
    if args.recover:
        return
    if args.expect_commit:
        print(f'Deploying {check_commit(args.root, args.expect_commit)[:12]}', flush=True)
    if args.skip_preflight:
        print('Preflight skipped on request', flush=True)
    else:
        run_preflight(args.root)
    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(signum, _raise_on_signal)
    deadline = time.monotonic() + args.timeout
    pending = list(args.ports)
    pid = os.getpid()
    while pending:
        port = next_port(database, pending)
        restart_one(database, port, args.root, deadline, pid)
        pending.remove(port)


if __name__ == '__main__':
    main()
