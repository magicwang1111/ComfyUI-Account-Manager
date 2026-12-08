"""Sample memory, disk, checkpoints and queue state over time (P1-F).

Read-only. Appends one JSON line per sample, so a long run can be summarised
at any point and survives restarts of this script:

    nohup python tools/resource_observer.py observe --out obs.jsonl --hours 24 --interval 300 &
    python tools/resource_observer.py summarize obs.jsonl

Each sample records MemAvailable, free disk, the checkpoint directory size
and file count, scheduler database file sizes, jobs by status, cloud calls by
state, the latest checkpoint collection reasons and any paused ports.
"""

import argparse
import importlib.util
import json
import os
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def process_snapshot(histories=None):
    spec = importlib.util.spec_from_file_location('am_resource_metrics', ROOT / 'utils/resource_metrics.py')
    metrics = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(metrics)
    histories = {} if histories is None else histories
    rows = []
    for port, pids in sorted(metrics.process_ids().items()):
        for pid in pids:
            try:
                row = metrics.sample_process(pid, port)
                rows.append(histories.setdefault((port, pid), metrics.ResourceHistory()).update(row))
            except (OSError, ValueError) as error:
                rows.append({'instance_port': port, 'pid': pid, 'error': type(error).__name__})
    live = {(row['instance_port'], row['pid']) for row in rows}
    for key in list(histories):
        if key not in live: del histories[key]
    return {'at': time.time(), 'instances': rows}


def mem_available():
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None


def directory_usage(path):
    total = files = 0
    for directory, _, names in os.walk(path):
        for name in names:
            try:
                total += os.path.getsize(os.path.join(directory, name))
                files += 1
            except OSError:
                pass
    return total, files


def _query(db, sql, args=()):
    try:
        return db.execute(sql, args).fetchall()
    except sqlite3.OperationalError:
        return []


def sample(root=ROOT, now=None):
    now = time.time() if now is None else now
    database = root / "scheduler.sqlite3"
    checkpoints = root / "workflow_checkpoints"
    checkpoint_bytes, checkpoint_files = directory_usage(checkpoints) if checkpoints.exists() else (0, 0)
    data = {
        "at": now,
        "mem_available": mem_available(),
        "disk_free": shutil.disk_usage(root).free,
        "checkpoint_bytes": checkpoint_bytes,
        "checkpoint_files": checkpoint_files,
        "db_files": {name: os.path.getsize(root / name) for name in
                     ("scheduler.sqlite3", "scheduler.sqlite3-wal", "history.sqlite3", "agent_tasks.sqlite3")
                     if (root / name).exists()},
    }
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=30)) as db:
        # Only index-covered queries: scheduler_jobs rows carry large payloads,
        # and reading a column stored after them walks their overflow pages.
        data["job_totals"] = dict(_query(db, "SELECT status, COUNT(*) FROM scheduler_jobs "
                                             "INDEXED BY scheduler_jobs_status_priority GROUP BY status"))
        data["jobs"] = {k: v for k, v in data["job_totals"].items() if k in ("queued", "running", "waiting")}
        data["cloud_calls"] = dict(_query(db, "SELECT state, COUNT(*) FROM scheduler_cloud_calls GROUP BY state"))
        data["gc_reasons"] = dict(_query(db, "SELECT reason, COUNT(*) FROM scheduler_checkpoint_gc GROUP BY reason"))
        data["reclaimed_bytes_total"] = (_query(db, "SELECT COALESCE(SUM(reclaimed_bytes),0) "
                                                    "FROM scheduler_checkpoint_gc") or [(0,)])[0][0]
        data["paused_ports"] = [row[0] for row in _query(db, "SELECT port FROM scheduler_draining_workers")]
        data["api_log_max_sequence"] = (_query(db, "SELECT MAX(sequence) FROM scheduler_api_logs")
                                        or [(None,)])[0][0]
    return data


def observe(out, hours, interval, root=ROOT, clock=time.time, sleep=time.sleep):
    end = clock() + hours * 3600
    while True:
        try:
            line = sample(root, clock())
        except Exception as error:  # keep observing through a transient lock or I/O error
            line = {"at": clock(), "error": f"{type(error).__name__}: {error}"}
        with open(out, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, ensure_ascii=False) + "\n")
        if clock() + interval > end:
            return
        sleep(interval)


def summarize(path):
    samples, errors = [], 0
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            row = json.loads(line)
            if "error" in row:
                errors += 1
            else:
                samples.append(row)
    if not samples:
        return {"samples": 0, "errors": errors}

    def low(key):
        values = [s[key] for s in samples if s.get(key) is not None]
        return min(values) if values else None

    first, last = samples[0], samples[-1]
    finished = {status: last.get("job_totals", {}).get(status, 0) - first.get("job_totals", {}).get(status, 0)
                for status in ("completed", "failed", "cancelled", "worker_lost")}
    gib = 1024 ** 3
    return {
        "samples": len(samples),
        "errors": errors,
        "hours": round((last["at"] - first["at"]) / 3600, 2),
        "min_mem_available_gib": round(low("mem_available") / gib, 2) if low("mem_available") else None,
        "min_disk_free_gib": round(low("disk_free") / gib, 2),
        "checkpoint_gib": {"first": round(first["checkpoint_bytes"] / gib, 3),
                           "last": round(last["checkpoint_bytes"] / gib, 3),
                           "max": round(max(s["checkpoint_bytes"] for s in samples) / gib, 3)},
        "scheduler_db_growth_mib": round((last["db_files"].get("scheduler.sqlite3", 0)
                                          - first["db_files"].get("scheduler.sqlite3", 0)) / 1024 ** 2, 1),
        "finished_jobs": dict(finished),
        "reclaimed_gib": round((last["reclaimed_bytes_total"] - first["reclaimed_bytes_total"]) / gib, 3),
        "last_gc_reasons": last.get("gc_reasons", {}),
        "paused_port_samples": sum(1 for s in samples if s.get("paused_ports")),
        "api_log_rows_added": ((last.get("api_log_max_sequence") or 0) - (first.get("api_log_max_sequence") or 0)),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    resources = sub.add_parser('resources', help='Read-only process FD/TCP sampling, no scheduler queries')
    resources.add_argument('--out', type=Path)
    resources.add_argument('--interval', type=float, default=60)
    resources.add_argument('--samples', type=int, default=1, help='0 means continuous')
    run = sub.add_parser("observe")
    run.add_argument("--out", required=True)
    run.add_argument("--hours", type=float, default=24)
    run.add_argument("--interval", type=float, default=60)
    run.add_argument("--root", type=Path, default=ROOT)
    show = sub.add_parser("summarize")
    show.add_argument("path")
    args = parser.parse_args()
    if args.command == 'resources':
        if args.interval < 10 or args.samples < 0: parser.error('interval >= 10; samples >= 0')
        histories, count = {}, 0
        while True:
            row = process_snapshot(histories)
            line = json.dumps(row, ensure_ascii=False)
            if args.out:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                # Bound standalone logs even if an operator forgets rotation.
                if args.out.exists() and args.out.stat().st_size >= 32 * 1024 * 1024:
                    os.replace(args.out, args.out.with_suffix('.jsonl.1'))
                with args.out.open('a', encoding='utf-8') as handle:
                    os.chmod(args.out, 0o600)
                    handle.write(line + '\n')
            else: print(line, flush=True)
            count += 1
            if args.samples and count >= args.samples: break
            time.sleep(args.interval)
    elif args.command == "observe":
        observe(args.out, args.hours, args.interval, args.root)
    else:
        print(json.dumps(summarize(args.path), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
