"""Read-only storage report for the scheduler database (P1-A).

Opens the database with ``mode=ro`` and never writes. Reports file sizes,
per-table and per-index page usage (dbstat), and for ``scheduler_api_logs``
the daily row and byte growth, the largest URL groups and how much of it is
errors, successful polls and other traffic.

Run with low I/O priority on a live server, e.g.:

    ionice -c3 nice -n 19 python tools/db_storage_report.py scheduler.sqlite3 --out report.json
"""

import argparse
import json
import os
import sqlite3
import time
from contextlib import closing
from urllib.parse import urlsplit

DAY = 86400


def _connect(path):
    connection = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    return connection


def file_sizes(path):
    sizes = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = path + suffix
        if os.path.exists(candidate):
            sizes[os.path.basename(candidate)] = os.path.getsize(candidate)
    return sizes


def object_sizes(db):
    """Bytes per table and index; empty if dbstat is not compiled in."""
    try:
        rows = db.execute(
            "SELECT name, SUM(pgsize) AS bytes, COUNT(*) AS pages FROM dbstat GROUP BY name ORDER BY bytes DESC"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    kinds = {row["name"]: row["type"] for row in db.execute("SELECT name, type FROM sqlite_master")}
    return [{"name": row["name"], "type": kinds.get(row["name"], "internal"),
             "bytes": row["bytes"], "pages": row["pages"]} for row in rows]


def table_counts(db):
    counts = {}
    for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        counts[name] = db.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
    return counts


def _route(url):
    parts = urlsplit(url or "")
    path = parts.path or "/"
    # Collapse ids so one endpoint is one group.
    pieces = [("{id}" if any(c.isdigit() for c in piece) and len(piece) > 8 else piece)
              for piece in path.split("/")]
    return f"{parts.netloc}{'/'.join(pieces)}"


def classify(method, status, has_error):
    if has_error or status is None or status >= 400:
        return "error"
    return "get_ok" if method == "GET" else "other_ok"


def api_log_report(db, now, days=14, top=20, progress=None):
    """One pass over scheduler_api_logs reading only lengths, never blob contents.

    ``length()`` of a BLOB comes from the record header, so overflow pages
    holding request and response bodies are not read.
    """
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduler_api_logs'").fetchone():
        return {}
    daily, kinds, routes, prompts = {}, {}, {}, {}
    old = {"rows": 0, "bytes": 0}
    old_by_kind = {}
    largest = []
    rows = 0
    oldest = newest = None
    for row in db.execute(
        """
        SELECT sequence, prompt_id, recorded_at, method, url, response_status, error IS NOT NULL,
               COALESCE(LENGTH(request_body),0)+COALESCE(LENGTH(response_body),0)
               +LENGTH(request_headers)+LENGTH(response_headers)+LENGTH(url)+COALESCE(LENGTH(error),0)
        FROM scheduler_api_logs
        """
    ):
        sequence, prompt_id, recorded_at, method, url, status, has_error, size = row
        rows += 1
        if progress and rows % 200000 == 0:
            progress(rows)
        oldest = recorded_at if oldest is None else min(oldest, recorded_at)
        newest = recorded_at if newest is None else max(newest, recorded_at)
        kind = classify(method, status, has_error)
        entry = kinds.setdefault(kind, {"kind": kind, "rows": 0, "bytes": 0})
        entry["rows"] += 1
        entry["bytes"] += size
        age = now - recorded_at
        if age < days * DAY:
            bucket = daily.setdefault(int(age // DAY), {"days_ago": int(age // DAY), "rows": 0, "bytes": 0})
            bucket["rows"] += 1
            bucket["bytes"] += size
        if age < 7 * DAY:
            key = f"{method} {_route(url)}"
            group = routes.setdefault(key, {"route": key, "rows": 0, "bytes": 0})
            group["rows"] += 1
            group["bytes"] += size
            prompts[prompt_id] = prompts.get(prompt_id, 0) + 1
        if age >= 30 * DAY:
            old["rows"] += 1
            old["bytes"] += size
            slot = old_by_kind.setdefault(kind, {"rows": 0, "bytes": 0})
            slot["rows"] += 1
            slot["bytes"] += size
        if len(largest) < 10 or size > largest[-1]["bytes"]:
            largest.append({"sequence": sequence, "prompt_id": prompt_id[:8], "method": method, "bytes": size})
            largest.sort(key=lambda item: -item["bytes"])
            del largest[10:]
    counts = list(prompts.values())
    return {
        "rows": rows, "oldest_at": oldest, "newest_at": newest,
        "daily_last_days": sorted(daily.values(), key=lambda d: d["days_ago"]),
        "by_kind": sorted(kinds.values(), key=lambda k: -k["bytes"]),
        "top_routes_7d": sorted(routes.values(), key=lambda g: -g["bytes"])[:top],
        "largest_rows": largest,
        "rows_per_prompt_7d": {"avg": (sum(counts) / len(counts)) if counts else None,
                               "max": max(counts) if counts else None},
        "older_than_30d": dict(old, by_kind=old_by_kind),
    }


def report(path, now=None, pages=True, progress=None):
    now = time.time() if now is None else now
    started = time.monotonic()
    with closing(_connect(path)) as db:
        result = {
            "database": os.path.abspath(path),
            "generated_at": now,
            "files": file_sizes(path),
            "page_size": db.execute("PRAGMA page_size").fetchone()[0],
            "page_count": db.execute("PRAGMA page_count").fetchone()[0],
            "freelist_count": db.execute("PRAGMA freelist_count").fetchone()[0],
            "objects": object_sizes(db) if pages else [],
            "row_counts": table_counts(db),
            "api_logs": api_log_report(db, now, progress=progress),
        }
    result["elapsed_seconds"] = round(time.monotonic() - started, 1)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    parser.add_argument("--out")
    parser.add_argument("--no-pages", action="store_true", help="skip the dbstat page scan (a full read of the file)")
    args = parser.parse_args()
    data = report(args.database, pages=not args.no_pages,
                  progress=lambda n: print(f"api_logs rows scanned: {n}", flush=True))
    text = json.dumps(data, ensure_ascii=False, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
