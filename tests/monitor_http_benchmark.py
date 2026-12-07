"""Authenticated real-TCP API benchmark against existing synthetic benchmarks.

Requires outputs of monitor_benchmark.py and monitor_resource_benchmark.py.
It never prints or writes plaintext credentials and never contacts cloud APIs.
"""

import argparse
import asyncio
import json
import math
import secrets
import sqlite3
import statistics
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bcrypt
from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer

from monitor.api import STATE, create_app
from monitor.config import Config
from monitor.sampling import ResourceHistory


def prepare(benchmark, resources):
    task_evidence = json.loads((benchmark / "result.json").read_text(encoding="utf-8"))
    resource_evidence = json.loads((resources / "resource-result.json").read_text(encoding="utf-8"))
    if task_evidence.get("synthetic_only") is not True or resource_evidence.get("synthetic_only") is not True:
        raise ValueError("Only synthetic benchmark directories are accepted")
    target, resource = benchmark / "monitor.sqlite3", resources / "resources.sqlite3"
    if target.samefile(resource):
        raise ValueError("Resource input must differ from task database")
    ResourceHistory(target)
    with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as db:
        # Both paths are verified synthetic benchmark artifacts; only target
        # tables are replaced. The attached resource database is read-only.
        db.execute("ATTACH DATABASE ? AS synthetic_resources", (resource.as_uri() + "?mode=ro",))
        with db:
            for kind in ("host", "port", "owner"):
                for grain in ("minute", "hour"):
                    table = f"{kind}_{grain}"
                    db.execute(f"DELETE FROM main.{table}")
                    db.execute(f"INSERT INTO main.{table} SELECT * FROM synthetic_resources.{table}")
        end = db.execute("SELECT MAX(last) FROM host_minute").fetchone()[0]
        rows = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    return end, rows


async def benchmark_http(directory, resources):
    directory, resources = Path(directory).resolve(), Path(resources).resolve()
    end, rows = prepare(directory, resources)
    password = secrets.token_urlsafe(30)
    digest = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
    records = {f"user-{i:03}": {"username": f"synthetic-user-{i}", "password": digest} for i in range(102)}
    records["benchmark-admin"] = {"username": "synthetic-benchmark-admin", "password": digest, "admin": True}
    users_path = directory / ("http-accounts-" + secrets.token_hex(6) + ".json")
    users_path.write_text(json.dumps(records), encoding="utf-8")
    config = Config(directory / "scheduler.sqlite3", users_path, directory / "monitor.sqlite3", demo=True)
    app = create_app(config, background=True)
    client = TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True))
    await client.start_server()
    config.port = client.server.port
    result = {"synthetic_only": True, "real_tcp": True, "background_sampling": True, "task_rows": rows,
              "resource_days": 30, "repeats": 30, "includes": "HTTP+auth+metadata+task/resource queries+JSON encoding/decoding"}
    try:
        response = await client.post("/api/login", json={"username": "synthetic-benchmark-admin", "password": password},
                                     headers={"Origin": config.origin})
        if response.status != 200:
            raise RuntimeError("Synthetic administrator login failed")
        await response.read()
        deadline = time.monotonic() + 20
        while app[STATE].snapshot is None:
            if time.monotonic() > deadline:
                raise RuntimeError("Background snapshot unavailable")
            await asyncio.sleep(.1)

        async def measure(path, query=None, repeats=30, json_body=True):
            values, response_bytes = [], 0
            for i in range(repeats + 1):
                began = time.perf_counter()
                response = await client.get(path, params=query)
                content = await response.read()
                if response.status != 200:
                    raise RuntimeError(f"Benchmark request {path} returned {response.status}")
                if json_body:
                    json.loads(content)
                elapsed = (time.perf_counter() - began) * 1000
                if i:
                    values.append(elapsed)
                response_bytes = len(content)
            return {"p50_ms": statistics.median(values), "p95_ms": sorted(values)[math.ceil(.95 * len(values)) - 1],
                    "max_ms": max(values), "n": len(values), "response_bytes": response_bytes}

        day = {"from": end - 86400, "to": end}
        seven = {"from": end - 7 * 86400, "to": end, "grain": "hour"}
        thirty = {"from": end - 30 * 86400, "to": end, "grain": "day"}
        result["queries"] = {
            "homepage_html": await measure("/", json_body=False),
            "overview": await measure("/api/overview"),
            "recent": await measure("/api/jobs", {"status": "terminal", "time_basis": "finished", "limit": 20}),
            "jobs_24h": await measure("/api/jobs", day),
            "users_30d": await measure("/api/users", thirty),
            "series_7d": await measure("/api/series", seven),
            "series_30d": await measure("/api/series", thirty),
        }
        result["export_csv"] = await measure("/api/export.csv", {**day, "kind": "jobs"}, repeats=3, json_body=False)
        # Measure the real default five-second synchronization loop, not a direct
        # tick call. The source is a verified synthetic workload created above.
        prompt_id = "http-live-" + secrets.token_hex(8)
        with closing(sqlite3.connect(config.scheduler)) as db, db:
            db.execute("INSERT INTO scheduler_jobs(prompt_id,owner_id,status,submitted_at) VALUES(?,?,'queued',?)",
                       (prompt_id, "user-000", time.time()))
        deadline = time.monotonic() + 12
        while True:
            response = await client.get("/api/jobs", params={"prompt_id": prompt_id})
            payload = await response.json()
            if payload.get("items"):
                break
            if time.monotonic() > deadline:
                raise RuntimeError("New synthetic task did not synchronize")
            await asyncio.sleep(.2)
        with closing(sqlite3.connect(config.scheduler)) as db, db:
            db.execute("UPDATE scheduler_jobs SET status='completed',started_at=submitted_at,finished_at=? WHERE prompt_id=?",
                       (time.time(), prompt_id))
        started = time.monotonic()
        while True:
            response = await client.get("/api/jobs", params={"prompt_id": prompt_id, "status": "terminal"})
            payload = await response.json()
            if payload.get("items"):
                result["completion_visibility_seconds"] = time.monotonic() - started
                break
            if time.monotonic() - started > 12:
                raise RuntimeError("Completed task exceeded two refresh cycles")
            await asyncio.sleep(.2)
        result["all_hot_p95_below_1s"] = all(value["p95_ms"] < 1000 for value in result["queries"].values())
        result["source_errors"] = app[STATE].sync_error
        result["sampling_errors"] = app[STATE].sample_error
    finally:
        await client.close()
    output = directory / "http-result.json"
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", required=True)
    parser.add_argument("--resources", required=True)
    args = parser.parse_args()
    asyncio.run(benchmark_http(args.benchmark, args.resources))
