"""Restart CPU workers only after an atomic check that they own no running job."""

import argparse
import os
import signal
import socket
import sqlite3
import subprocess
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ports', nargs='+', type=int)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--timeout', type=int, default=3600)
    args = parser.parse_args()
    if any(port not in range(8180, 8188) for port in args.ports):
        parser.error('CPU worker ports must be 8180..8187')
    database = args.root / 'scheduler.sqlite3'
    deadline = time.monotonic() + args.timeout
    pending = list(args.ports)
    drain_workers(database, pending, True)
    while pending and time.monotonic() < deadline:
        for port in list(pending):
            since = time.time()
            if not stop_idle(database, port):
                continue
            print(f'{port}: idle worker stopped; starting committed code', flush=True)
            subprocess.run(['bash', str(args.root / 'deploy-cpu-manage.sh'), 'restart', str(port)], check=True)
            ready_deadline = time.monotonic() + 180
            while not ready(database, port, since, args.root / 'logs' / 'instances'):
                if time.monotonic() >= ready_deadline:
                    raise RuntimeError(f'Worker {port} did not become ready')
                time.sleep(2)
            print(f'{port}: ready, both plugins loaded', flush=True)
            drain_workers(database, [port], False)
            pending.remove(port)
        if pending:
            print(f'Waiting for running jobs on {pending}', flush=True)
            time.sleep(5)
    if pending:
        drain_workers(database, pending, False)
        raise RuntimeError(f'Timed out without interrupting active jobs: {pending}')


if __name__ == '__main__':
    main()
