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


def api_log_report(db, now, days=14, top=20):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='scheduler_api_logs'").fetchone():
        return {}
    span = db.execute("SELECT COUNT(*), MIN(recorded_at), MAX(recorded_at) FROM scheduler_api_logs").fetchone()
    size_expr = ("COALESCE(LENGTH(request_body),0)+COALESCE(LENGTH(response_body),0)"
                 "+LENGTH(request_headers)+LENGTH(response_headers)+LENGTH(url)+COALESCE(LENGTH(error),0)")
    daily = [dict(row) for row in db.execute(
        f"""
        SELECT CAST((recorded_at - ?) / {DAY} AS INTEGER) AS days_ago, COUNT(*) AS rows, SUM({size_expr}) AS bytes
        FROM scheduler_api_logs WHERE recorded_at >= ?
        GROUP BY days_ago ORDER BY days_ago DESC
        """, (now, now - days * DAY))]
    for row in daily:
        row["days_ago"] = -row["days_ago"]
    classes = [dict(row) for row in db.execute(
        f"""
        SELECT CASE
                 WHEN error IS NOT NULL OR response_status IS NULL OR response_status >= 400 THEN 'error'
                 WHEN method = 'GET' THEN 'get_ok'
                 ELSE 'other_ok' END AS kind,
               COUNT(*) AS rows, SUM({size_expr}) AS bytes
        FROM scheduler_api_logs GROUP BY kind
        """)]
    groups = {}
    for row in db.execute(
        f"SELECT method, url, {size_expr} AS bytes FROM scheduler_api_logs WHERE recorded_at >= ?",
        (now - 7 * DAY,),
    ):
        key = f"{row['method']} {_route(row['url'])}"
        entry = groups.setdefault(key, {"route": key, "rows": 0, "bytes": 0})
        entry["rows"] += 1
        entry["bytes"] += row["bytes"] or 0
    largest = [dict(row) for row in db.execute(
        f"SELECT sequence, prompt_id, method, {size_expr} AS bytes FROM scheduler_api_logs "
        f"ORDER BY bytes DESC LIMIT 10")]
    for row in largest:
        row["prompt_id"] = row["prompt_id"][:8]
    per_prompt = db.execute(
        "SELECT AVG(n), MAX(n) FROM (SELECT COUNT(*) AS n FROM scheduler_api_logs "
        "WHERE recorded_at >= ? GROUP BY prompt_id)", (now - 7 * DAY,)).fetchone()
    return {
        "rows": span[0], "oldest_at": span[1], "newest_at": span[2],
        "daily_last_days": daily,
        "by_kind": classes,
        "top_routes_7d": sorted(groups.values(), key=lambda g: -g["bytes"])[:top],
        "largest_rows": largest,
        "rows_per_prompt_7d": {"avg": per_prompt[0], "max": per_prompt[1]},
        "older_than_30d": dict(db.execute(
            f"SELECT COUNT(*) AS rows, SUM({size_expr}) AS bytes FROM scheduler_api_logs WHERE recorded_at < ?",
            (now - 30 * DAY,)).fetchone()),
    }


def report(path, now=None):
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
            "objects": object_sizes(db),
            "row_counts": table_counts(db),
            "api_logs": api_log_report(db, now),
        }
    result["elapsed_seconds"] = round(time.monotonic() - started, 1)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database")
    parser.add_argument("--out")
    args = parser.parse_args()
    data = report(args.database)
    text = json.dumps(data, ensure_ascii=False, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            handle.write(text)
    else:
        print(text)


if __name__ == "__main__":
    main()
