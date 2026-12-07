"""Synthetic 30-day/8-port resource benchmark; output stays outside the repository."""

import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from monitor.sampling import HOST_VALUES, PORT_VALUES, ResourceHistory
from monitor.store import Store
from monitor_benchmark import timed


def benchmark(directory):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "resources.sqlite3"
    if path.exists():
        raise ValueError("Choose a fresh directory; existing database is never overwritten")
    Store(path)
    history = ResourceHistory(path)
    end = int(time.time() // 3600) * 3600
    start = end - 30 * 86400
    started = time.perf_counter()
    with closing(sqlite3.connect(path)) as db:
        for begin in range(start, end, 60 * 1000):
            hosts, ports, owners = [], [], []
            for bucket in range(begin, min(end, begin + 60 * 1000), 60):
                host = {key: 1200 if key.endswith('_sum') else 60 if key.endswith('_seconds') else 20 for key in HOST_VALUES}
                hosts.append((bucket, bucket, bucket + 60, 12, *(host[key] for key in HOST_VALUES)))
                for port in range(8180, 8188):
                    value = {key: 0 for key in PORT_VALUES}
                    value.update(sample_seconds=60, known_seconds=60, online_seconds=60, determinate_seconds=60,
                                 busy_seconds=15, cpu_sum=1200, cpu_seconds=60, cpu_peak=20,
                                 rss_sum=60 * 1024**3, rss_seconds=60, rss_peak=1024**3)
                    ports.append((bucket, port, bucket, bucket + 60, 12, *(value[key] for key in PORT_VALUES)))
                    owners.append((bucket, port, f"user-{(bucket // 60 + port) % 100:03}", bucket, bucket + 60, 15))
            db.executemany(f"INSERT INTO host_minute VALUES({','.join('?' for _ in range(4 + len(HOST_VALUES)))})", hosts)
            db.executemany(f"INSERT INTO port_minute VALUES({','.join('?' for _ in range(5 + len(PORT_VALUES)))})", ports)
            db.executemany("INSERT INTO owner_minute VALUES(?,?,?,?,?,?)", owners)
            db.commit()
    result = {"synthetic_only": True, "days": 30, "ports": 8, "host_rows": 43200, "port_rows": 345600,
              "owner_rows": 345600, "seed_seconds": time.perf_counter() - started,
              "database_bytes_before_rollup": path.stat().st_size}
    started = time.perf_counter()
    history.cleanup(end)
    result["cleanup_seconds"] = time.perf_counter() - started
    # Model a running collector: each completed hour has durable exact
    # aggregates. Current/boundary/invalidated hours still use minute rows.
    result["series_7d"] = timed(lambda: history.series(end - 7 * 86400, end, grain="hour"))
    result["series_30d"] = timed(lambda: history.series(start, end, grain="day"))
    started = time.perf_counter()
    history.cleanup(end)
    result["repeat_cleanup_seconds"] = time.perf_counter() - started
    result["database_bytes_after_rollup"] = path.stat().st_size
    result["daily_bytes_estimate"] = result["database_bytes_after_rollup"] / 30
    result["all_hot_p95_below_1s"] = all(result[key]["p95_ms"] < 1000 for key in ("series_7d", "series_30d"))
    (directory / "resource-result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True)
    benchmark(parser.parse_args().directory)
