"""Reproducible synthetic-only benchmark. Never point this at production data.

python tests/monitor_benchmark.py --directory /tmp/comfy-monitor-bench
Outputs data and JSON evidence exclusively to the explicitly provided directory.
"""

import argparse
import json
import math
import multiprocessing
import os
import platform
import sqlite3
import statistics
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import psutil

from monitor.reports import Reports
from monitor.source import Source
from monitor.store import Store, SyncEngine
from test_monitor_sync import make_source


def percentile(values, q):
    return sorted(values)[max(0, math.ceil(len(values) * q) - 1)] if values else None


def timed(function, repeats=30):
    function()
    values = []
    for _ in range(repeats):
        start = time.perf_counter()
        function()
        values.append((time.perf_counter() - start) * 1000)
    return {"p50_ms": statistics.median(values), "p95_ms": percentile(values, .95), "max_ms": max(values), "n": len(values)}


def writer(path, stop, sender):
    """Separate process approximating ordinary scheduler enqueue/complete writes."""
    latencies, errors, count = [], 0, 0
    with closing(sqlite3.connect(path, timeout=.25)) as db:
        while not stop.is_set():
            start = time.perf_counter()
            try:
                now = time.time()
                prompt_id = f"load-{os.getpid()}-{count}"
                db.execute("INSERT INTO scheduler_jobs(prompt_id,owner_id,status,submitted_at,payload) VALUES(?,?,'queued',?,?)",
                           (prompt_id, "user-000", now, '{"synthetic_large_field":"' + "x" * 8192 + '"}'))
                db.execute("UPDATE scheduler_jobs SET status='running',started_at=?,worker_port=8180 WHERE prompt_id=?", (now, prompt_id))
                db.execute("UPDATE scheduler_jobs SET status='completed',finished_at=? WHERE prompt_id=?", (time.time(), prompt_id))
                db.commit()
            except sqlite3.OperationalError:
                db.rollback()
                errors += 1
            latencies.append((time.perf_counter() - start) * 1000)
            count += 1
            stop.wait(.02)
    sender.send({"transactions": count, "lock_errors": errors,
                 "p50_ms": statistics.median(latencies) if latencies else None,
                 "p95_ms": percentile(latencies, .95), "max_ms": max(latencies) if latencies else None})
    sender.close()


class Load:
    def __init__(self, path):
        ctx = multiprocessing.get_context("spawn")
        self.stop = ctx.Event()
        self.receive, sender = ctx.Pipe(duplex=False)
        self.process = ctx.Process(target=writer, args=(str(path), self.stop, sender))

    def __enter__(self):
        self.process.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.result = self.receive.recv()
        self.process.join(10)
        if self.process.exitcode != 0:
            raise RuntimeError("Synthetic writer failed")


def benchmark(directory, rows=100000):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    source_path, monitor_path = directory / "scheduler.sqlite3", directory / "monitor.sqlite3"
    if source_path.exists() or monitor_path.exists():
        raise ValueError("Benchmark directory already contains databases; choose a fresh directory")
    make_source(source_path)
    now = time.time()
    data = {"synthetic_only": True, "platform": platform.platform(), "python": platform.python_version(),
            "logical_cpus": psutil.cpu_count(), "memory_bytes": psutil.virtual_memory().total,
            "rows": rows, "payload_bytes_per_row": 8192, "timestamp": now}
    payload = '{"synthetic_workflow":"' + "x" * 8192 + '"}'
    started = time.perf_counter()
    with closing(sqlite3.connect(source_path)) as db:
        for begin in range(0, rows, 1000):
            batch = []
            for i in range(begin, min(rows, begin + 1000)):
                submitted = now - (rows - i) / rows * 30 * 86400
                status = "failed" if i % 10 == 0 else "cancelled" if i % 17 == 0 else "worker_lost" if i % 113 == 0 else "completed"
                if i >= rows - 8:
                    status = "running"
                elif i >= rows - 30:
                    status = "waiting"
                elif i >= rows - 100:
                    status = "queued"
                ended = None if status in ("running", "queued", "waiting") else submitted + 60 + i % 300
                error = repr(("execution_error", {"node_id": "35", "exception_type": "RateLimitError", "status_code": 429})) if status == "failed" else ""
                batch.append((f"bench-{i:08}", f"user-{i % 100:03}", 8180 + i % 8,
                              None if status in ("waiting", "queued") else 8180 + (i + 3) % 8,
                              payload, status, submitted, submitted + 5 + i % 20, ended, error))
            db.executemany("INSERT INTO scheduler_jobs(prompt_id,owner_id,ingress_port,worker_port,payload,status,submitted_at,started_at,finished_at,error) VALUES(?,?,?,?,?,?,?,?,?,?)", batch)
            db.commit()
    data["seed_seconds"] = time.perf_counter() - started
    data["source_bytes"] = source_path.stat().st_size
    source = Source(source_path)
    store = Store(monitor_path)
    engine = SyncEngine(source, store, batch_size=200)
    reports = Reports(store)
    accounts = {f"user-{i:03}": {"username": f"合成用户 {i}"} for i in range(102)}
    with Load(source_path) as off:
        time.sleep(3)
    data["writer_off"] = off.result
    process = psutil.Process()
    cpu_before = sum(process.cpu_times()[:2])
    started = time.perf_counter()
    sample_latencies, ticks, maximum_rss = [], 0, 0
    with Load(source_path) as importing:
        while True:
            result = engine.tick()
            if not result["ok"]:
                raise RuntimeError(result["error_code"])
            sample_start = time.perf_counter()
            source.snapshot()
            sample_latencies.append((time.perf_counter() - sample_start) * 1000)
            maximum_rss = max(maximum_rss, process.memory_info().rss)
            ticks += 1
            if result["backfill_complete"]:
                break
    elapsed = time.perf_counter() - started
    data.update(import_seconds=elapsed, import_ticks=ticks, peak_rss_bytes=maximum_rss,
                import_cpu_percent_one_core=(sum(process.cpu_times()[:2]) - cpu_before) / elapsed * 100,
                writer_backfill=importing.result,
                source_snapshot_during_import={"p50_ms": statistics.median(sample_latencies), "p95_ms": percentile(sample_latencies, .95), "max_ms": max(sample_latencies)})
    with Load(source_path) as steady:
        start = time.perf_counter()
        while time.perf_counter() - start < 3:
            engine.tick()
            source.snapshot()
            time.sleep(.1)
    data["writer_steady"] = steady.result
    engine.tick()
    data["monitor_task_index_bytes"] = monitor_path.stat().st_size
    data["monitor_wal_bytes"] = Path(str(monitor_path) + "-wal").stat().st_size if Path(str(monitor_path) + "-wal").exists() else 0
    data["index_bytes_per_task"] = data["monitor_task_index_bytes"] / store.sync_status()["imported"]
    recent = {"status": "terminal", "time_basis": "finished", "limit": "20"}
    day = {"from": str(now - 86400), "to": str(now)}
    seven = {"from": str(now - 7 * 86400), "to": str(now), "grain": "hour"}
    thirty = {"from": str(now - 30 * 86400), "to": str(now), "grain": "day"}
    def overview():
        return source.snapshot(), store.sync_status(), reports.jobs(recent, accounts)
    data["hot_queries"] = {
        "overview": timed(overview), "recent": timed(lambda: reports.jobs(recent, accounts)),
        "jobs_24h": timed(lambda: reports.jobs(day, accounts)),
        "users_24h": timed(lambda: reports.users(day, accounts)),
        "users_30d": timed(lambda: reports.users(thirty, accounts)),
        "series_7d": timed(lambda: reports.series(seven, accounts)),
        "series_30d": timed(lambda: reports.series(thirty, accounts)),
    }
    export_start = time.perf_counter()
    count, cursor = 0, None
    while True:
        parameters = {**day, "limit": "200"}
        if cursor:
            parameters["cursor"] = cursor
        page = reports.jobs(parameters, accounts)
        count += len(page["items"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    data["export_query_seconds"] = time.perf_counter() - export_start
    data["export_rows"] = count
    with closing(source.connect()) as db:
        data["source_query_plans"] = {
            "counts": [tuple(row) for row in db.execute("EXPLAIN QUERY PLAN SELECT status,COUNT(*) FROM scheduler_jobs GROUP BY status")],
            "increment": [tuple(row) for row in db.execute("EXPLAIN QUERY PLAN SELECT sequence,prompt_id,status FROM scheduler_jobs WHERE sequence>? ORDER BY sequence LIMIT 200", (rows,))],
            "active": [tuple(row) for row in db.execute("EXPLAIN QUERY PLAN SELECT prompt_id,status FROM scheduler_jobs WHERE status='running' ORDER BY priority,sequence LIMIT 200")],
        }
    with closing(store.connect()) as db:
        data["monitor_query_plans"] = {
            "recent": [tuple(row) for row in db.execute("EXPLAIN QUERY PLAN SELECT * FROM jobs INDEXED BY jobs_finished WHERE status IN ('completed','failed','cancelled','worker_lost') ORDER BY finished_at DESC,prompt_id DESC LIMIT 20")],
            "range": [tuple(row) for row in db.execute("EXPLAIN QUERY PLAN SELECT status,submitted_at FROM jobs WHERE submitted_at>=? AND submitted_at<?", (now - 86400, now))],
        }
    data["notes"] = ["所有数据库和账号均为合成数据，没有连接或调用云端API。", "CPU/RSS来自基准主进程，写入负载在独立子进程。",
                     "导出测量为分页查询开销，HTTP CSV编码和浏览器下载由浏览器验收另测。", "任务索引增长按实际字节/任务报告；资源每日空间增长需结合采样基准。"]
    data["all_hot_p95_below_1s"] = all(row["p95_ms"] < 1000 for row in data["hot_queries"].values())
    (directory / "result.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True)
    parser.add_argument("--rows", type=int, default=100000)
    args = parser.parse_args()
    if args.rows < 100000:
        parser.error("Acceptance benchmark requires at least 100000 rows")
    benchmark(args.directory, args.rows)
