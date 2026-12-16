"""Conservative daily maintenance and exited-process recovery. No paid API calls."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from zoneinfo import ZoneInfo
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rolling = load('resource_rolling', ROOT / 'tools/rolling_restart_idle.py')
metrics = load('resource_metrics', ROOT / 'utils/resource_metrics.py')
storage = load('resource_storage', ROOT / 'monitor/connection_storage.py')


def port_open(port):
    try:
        with socket.create_connection(('127.0.0.1', port), timeout=2): return True
    except OSError: return False


def safe_database(database, port):
    """Fail closed on missing schema, queued/running/waiting work or unsettled calls.

    V1 deliberately postpones even persisted polling tasks instead of relying on
    unverified recovery compatibility of every third-party plugin.
    """
    with closing(sqlite3.connect(f'{Path(database).resolve().as_uri()}?mode=ro', uri=True, timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        if rolling.quarantined(db, port):
            return False, 'worker_quarantined'
        if db.execute("SELECT 1 FROM scheduler_jobs WHERE status IN ('running','queued','waiting') LIMIT 1").fetchone():
            return False, 'active_or_queued_scheduler_work'
        if db.execute("SELECT 1 FROM scheduler_cloud_calls WHERE state NOT IN ('succeeded','failed','cancelled') LIMIT 1").fetchone():
            return False, 'unsettled_cloud_call'
    return True, 'idle'


def snapshot(root, port):
    path = root / f'instance-{port}.json'
    row = json.loads(path.read_text(encoding='utf-8'))
    if time.time() - row['at'] > int(os.getenv('COMFYUI_SNAPSHOT_MAX_AGE', '130')): raise RuntimeError('stale_monitor_snapshot')
    if row['counts']['running'] is None or row['counts']['queued'] is None: raise RuntimeError('core_queue_unknown')
    if row['counts']['running'] or row['counts']['queued']: raise RuntimeError('core_queue_busy')
    if row['counts']['video_request_tasks'] or row['counts']['audio_request_tasks']:
        raise RuntimeError('media_transfer_active')
    return row


def record(report, **event):
    event['at'] = time.time()
    line = json.dumps(event, ensure_ascii=False)
    print(line, flush=True)
    report.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if report.exists() and report.stat().st_size > 32 * 1024 * 1024:
        os.replace(report, report.with_suffix('.jsonl.1'))
    with report.open('a', encoding='utf-8') as handle:
        os.chmod(report, 0o600)
        handle.write(line + '\n')


def maintenance_marker(args, port, phase):
    path = args.monitor_dir / f'maintenance-{port}.json'
    try: rows = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError: rows = []
    now = time.time()
    rows = [r for r in rows if r['at'] >= now - 7 * 86400][-999:]
    rows.append({'at': now, 'instance_port': port, 'phase': phase})
    storage.atomic_json(path, rows)


def failure_evidence(args, port):
    """Include only numeric diagnostics from a fresh, process-bound snapshot."""
    try:
        pids = metrics.process_ids().get(port, [])
        if len(pids) != 1:
            return {}
        data = json.loads((args.monitor_dir / f'worker-{port}.json').read_text(encoding='utf-8'))
        status, epoch = storage.validate_worker(data, port, pids[0], time.time())
        if not epoch:
            return {}
        result = {'thread': status, 'sample_age_ms': int((time.time() - data['at']) * 1000)}
        for key in ('loop_age_ms', 'recent_loop_delay_ms', 'heartbeat_failures'):
            if type(data.get(key)) is int and data[key] >= 0:
                result[key] = data[key]
        return result
    except (OSError, ValueError, TypeError, KeyError):
        return {}


def daily(args):
    if not args.dry_run and not args.approved_by: raise SystemExit('Daily maintenance needs explicit policy approval (--approved-by)')
    if not 0 <= datetime.now(ZoneInfo('Asia/Shanghai')).hour < 7:
        record(args.report, event='outside_daily_window', timezone='Asia/Shanghai')
        return
    database = args.root / 'scheduler.sqlite3'
    manager = args.manager
    preflight_done = False
    for port in args.ports:
        if datetime.now(ZoneInfo('Asia/Shanghai')).hour >= 7:
            record(args.report, event='window_ended')
            return
        try:
            safe, reason = safe_database(database, port)
            if not safe: raise RuntimeError(reason)
            row = snapshot(args.monitor_dir, port)
            pids = metrics.process_ids().get(port, [])
            if pids != [row['pid']]: raise RuntimeError('pid_mismatch')
            resource = metrics.sample_process(pids[0], port)
            if resource['lifecycle'] != row.get('lifecycle'): raise RuntimeError('lifecycle_mismatch')
            rolling.check_pressure({'min_mem_available': 6 * 2**30, 'max_load_per_cpu': .85, 'max_io_pressure': 30})
            rolling.check_others(database, [p for p in range(8180, 8188) if p != port])
        except (RuntimeError, OSError, ValueError, KeyError, sqlite3.Error) as error:
            record(args.report, event='skipped', port=port, reason=str(error)[:160])
            continue
        record(args.report, event='before_restart', port=port, resource=resource, dry_run=args.dry_run)
        if args.dry_run: continue
        # Keep production's critical paid-call/recovery preflight; a daily policy does not bypass it.
        if not preflight_done:
            rolling.run_preflight(args.root)
            preflight_done = True
        owner = os.getpid()
        if not rolling.claim_drain(database, port, owner):
            record(args.report, event='skipped', port=port, reason='already_draining')
            continue
        try:
            if datetime.now(ZoneInfo('Asia/Shanghai')).hour >= 7: raise RuntimeError('maintenance_window_ended')
            # Recheck after the claim block. No force-kill or manager restart action.
            safe, reason = safe_database(database, port)
            if not safe: raise RuntimeError(reason)
            snapshot(args.monitor_dir, port)
            since = time.time()
            maintenance_marker(args, port, 'before_restart')
            if not rolling.stop_idle(database, port, expected_pid=row['pid']): raise RuntimeError('worker_became_busy')
            subprocess.run(['bash', str(manager), 'start', str(port)], check=True, timeout=45)
            deadline = time.monotonic() + args.startup_seconds
            while True:
                pids = metrics.process_ids().get(port, [])
                # The old tmux pane can outlive its Python briefly. start may
                # initially report "already running" while the pane exits.
                # Retry only with neither a Python process nor a listener.
                if not pids and not port_open(port):
                    subprocess.run(['bash', str(manager), 'start', str(port)], check=True, timeout=45)
                if len(pids) == 1 and pids[0] != row['pid'] and rolling.ready(database, port, since, args.root / 'logs/instances'):
                    resource = metrics.sample_process(pids[0], port)
                    if resource['fd_soft'] != args.nofile: raise RuntimeError('nofile_verification_failed')
                    break
                if time.monotonic() >= deadline: raise RuntimeError('startup_verification_failed')
                time.sleep(2)
            rolling.stabilise(database, port, args.stabilise_seconds)
            rolling.check_others(database, [p for p in range(8180, 8188) if p != port])
            record(args.report, event='restart_verified', port=port, resource=resource)
            maintenance_marker(args, port, 'restart_verified')
        except Exception as error:
            record(args.report, event='maintenance_stopped', port=port, evidence=failure_evidence(args, port),
                   reason=type(error).__name__ + ':' + str(error)[:160])
            raise SystemExit(1)
        finally:
            rolling.release_drain(database, port, owner)


def recovery_decision(state, *, healthy, pids, listening, now, failures=3, max_attempts=3, backoff=300):
    state = dict(state)
    if healthy:
        state['failures'] = 0
        state['last_healthy_at'] = now
        return 'healthy', state
    state['failures'] = state.get('failures', 0) + 1
    state['attempts'] = [t for t in state.get('attempts', []) if now - t < 3600]
    if pids or listening: return 'alive_or_starting_do_not_restart', state
    if state['failures'] < failures: return 'confirming_exit', state
    if len(state['attempts']) >= max_attempts: return 'recovery_limit_alert', state
    delay = backoff * 2 ** max(0, len(state['attempts']) - 1)
    if state['attempts'] and now - state['attempts'][-1] < delay: return 'backoff', state
    return 'start_exited_instance', state


worker_evidence = storage.worker_evidence


def observe_workers(args):
    """Read-only with respect to workers, scheduling and restart budgets."""
    path = args.state_dir / 'worker-observations.json'
    try:
        previous = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(previous, dict):
            previous = {}
    except (OSError, ValueError):
        previous = {}
    processes = metrics.process_ids()
    for port in args.ports:
        pids = processes.get(port, [])
        file = args.monitor_dir / f'worker-{port}.json'
        if len(pids) != 1 or not file.exists():
            status, epoch = 'unknown', None
        else:
            status, epoch = worker_evidence(file, port, pids[0], time.time())
        identity = [status, epoch]
        if previous.get(str(port)) != identity:
            record(args.report, event='worker_observation', port=port, thread=status,
                   worker_epoch=epoch, would_isolate=status in ('dead', 'blocked', 'identity_conflict'),
                   dry_run=args.dry_run)
            previous[str(port)] = identity
    if previous and not args.dry_run:
        storage.atomic_json(path, previous)


def watchdog(args):
    if os.getenv('AM_WORKER_OBSERVE') == '1':
        try:
            observe_workers(args)
        except OSError as error:
            print(f'Worker observation unavailable errno={error.errno}', file=sys.stderr)
    path = args.state_dir / 'watchdog.json'
    try: states = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError: states = {}
    database = args.root / 'scheduler.sqlite3'
    for port in args.ports:
        pids = metrics.process_ids().get(port, [])
        healthy, detail = rolling.http_health(port)
        healthy = healthy and len(pids) == 1 and rolling.heartbeat_fresh(database, port, 120)
        previous = states.get(str(port), {})
        decision, state = recovery_decision(previous, healthy=healthy, pids=pids,
                    listening=port_open(port), now=time.time(), failures=args.failures,
                    max_attempts=args.max_attempts, backoff=args.backoff)
        states[str(port)] = state
        if decision == 'healthy':
            if previous.get('failures'):
                record(args.report, event='recovery_healthy', port=port,
                       resource=metrics.sample_process(pids[0], port))
            continue
        if pids and len(pids) == 1:
            live = metrics.sample_process(pids[0], port)
            decision = 'starting' if live['uptime_seconds'] < args.startup_seconds else 'alive_unhealthy_alert'
        record(args.report, event=decision, port=port, health=detail, pids=pids, dry_run=args.dry_run,
               evidence=failure_evidence(args, port) if decision == 'alive_unhealthy_alert' else {})
        if decision == 'start_exited_instance' and not args.dry_run:
            # Respect operator-owned pauses, not just this tool's file lock.
            with closing(sqlite3.connect(f'{database.resolve().as_uri()}?mode=ro', uri=True, timeout=2)) as db:
                if rolling.quarantined(db, port):
                    record(args.report, event='worker_quarantine_skip', port=port)
                    continue
                if db.execute('SELECT 1 FROM scheduler_draining_workers WHERE port=?', (port,)).fetchone():
                    record(args.report, event='maintenance_pause_skip', port=port)
                    continue
            state['attempts'].append(time.time())
            storage.atomic_json(path, states)  # persist before starting; a killed watchdog cannot erase attempts
            try:
                before = json.loads((args.monitor_dir / f'instance-{port}.json').read_text(encoding='utf-8'))
                record(args.report, event='exit_last_snapshot', port=port, at_snapshot=before['at'], resource=before.get('resource_summary'))
            except (OSError, ValueError, KeyError): pass
            # Recheck identity immediately before start; manager also checks tmux and port.
            if metrics.process_ids().get(port) or port_open(port): continue
            result = subprocess.run(['bash', str(args.manager), 'start', str(port)], timeout=45, check=False)
            record(args.report, event='recovery_start_requested', port=port, exit_code=result.returncode)
            if result.returncode: break
            # Verify on subsequent one-minute ticks; no second start while any process exists.
    if not args.dry_run: storage.atomic_json(path, states)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=['daily', 'watchdog', 'observe-workers', 'worker-recovery'])
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--manager', type=Path, default=Path('/mnt/Comfyui-admin/manage_comfyui.sh'))
    parser.add_argument('--monitor-dir', type=Path, default=Path(os.getenv('AM_MONITOR_DIR', ROOT / 'resource-monitor')))
    parser.add_argument('--state-dir', type=Path, default=Path('/var/lib/comfyui-resource-ops'))
    parser.add_argument('--report', type=Path)
    parser.add_argument('--ports', default=os.getenv('COMFYUI_DAILY_PORTS', '8180,8181,8182,8183'))
    parser.add_argument('--approved-by', default=os.getenv('COMFYUI_MAINTENANCE_APPROVED_BY'))
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--nofile', type=int, default=int(os.getenv('COMFYUI_NOFILE_LIMIT', '8192')))
    parser.add_argument('--startup-seconds', type=int, default=180)
    parser.add_argument('--stabilise-seconds', type=int, default=300)
    parser.add_argument('--failures', type=int, default=3)
    parser.add_argument('--max-attempts', type=int, default=3)
    parser.add_argument('--backoff', type=int, default=300)
    args = parser.parse_args()
    args.ports = list(dict.fromkeys(int(p) for p in args.ports.split(',')))
    if not args.ports or any(p not in range(8180, 8188) for p in args.ports): parser.error('ports must be 8180..8187')
    if min(args.failures, args.max_attempts, args.backoff, args.startup_seconds) <= 0: parser.error('positive limits required')
    args.report = args.report or args.state_dir / f'{args.mode}.jsonl'
    for signum in (signal.SIGTERM, signal.SIGINT): signal.signal(signum, rolling._raise_on_signal)
    if args.mode == 'worker-recovery':
        recovery = load('worker_recovery', ROOT / 'tools/worker_recovery.py')
        with rolling.operation_lock():
            recovery.Controller(args, sys.modules[__name__]).tick()
    elif args.mode == 'observe-workers':
        observe_workers(args)
    elif args.dry_run:
        (daily if args.mode == 'daily' else watchdog)(args)
    else:
        with rolling.operation_lock(): (daily if args.mode == 'daily' else watchdog)(args)


if __name__ == '__main__': main()
