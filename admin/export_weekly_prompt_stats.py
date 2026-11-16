#!/usr/bin/env python3
"""Export the previous week's per-user prompt statistics as a small CSV file."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import socket
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo


TIMEZONE = ZoneInfo("Asia/Shanghai")
COUNTED_STATUSES = ("completed", "failed", "cancelled")
DEFAULT_DATABASES = (
    Path("/mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager/scheduler.sqlite3"),
    Path(
        "/root/autodl-tmp/ComfyUI/custom_nodes/ComfyUI-Account-Manager/"
        "scheduler.sqlite3"
    ),
)


def previous_week(now: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime]:
    current = now.astimezone(TIMEZONE) if now else dt.datetime.now(TIMEZONE)
    this_monday = (current - dt.timedelta(days=current.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return this_monday - dt.timedelta(days=7), this_monday


def find_database(explicit: str | None) -> Path:
    if explicit:
        database = Path(explicit).expanduser().resolve()
        if not database.is_file():
            raise FileNotFoundError(f"scheduler database not found: {database}")
        return database
    script_base = Path(__file__).resolve().parent.parent
    sibling_database = (
        script_base
        / "ComfyUI"
        / "custom_nodes"
        / "ComfyUI-Account-Manager"
        / "scheduler.sqlite3"
    )
    for database in (sibling_database, *DEFAULT_DATABASES):
        if database.is_file():
            return database
    raise FileNotFoundError("scheduler.sqlite3 not found; pass --database explicitly")


def open_read_only(database: Path) -> sqlite3.Connection:
    uri = f"file:{quote(os.fspath(database), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=2)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=2000")
    connection.execute("PRAGMA cache_size=-2048")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.execute("PRAGMA threads=1")
    return connection


def sequence_bounds(
    connection: sqlite3.Connection, start_timestamp: float, end_timestamp: float
) -> tuple[int, int] | None:
    first = connection.execute(
        "SELECT sequence FROM scheduler_jobs ORDER BY sequence LIMIT 1"
    ).fetchone()
    last = connection.execute(
        "SELECT sequence FROM scheduler_jobs ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    if not first or not last:
        return None

    minimum = int(first["sequence"])
    maximum_exclusive = int(last["sequence"]) + 1

    def lower_bound(target: float) -> int:
        low, high = minimum, maximum_exclusive
        while low < high:
            middle = (low + high) // 2
            row = connection.execute(
                """
                SELECT sequence, submitted_at
                FROM scheduler_jobs
                WHERE sequence >= ?
                ORDER BY sequence
                LIMIT 1
                """,
                (middle,),
            ).fetchone()
            if row is None:
                high = middle
            elif float(row["submitted_at"]) < target:
                low = int(row["sequence"]) + 1
            else:
                high = middle
        return low

    return lower_bound(start_timestamp), lower_bound(end_timestamp)


def load_usernames(users_database: Path) -> dict[str, str]:
    if not users_database.is_file():
        return {}
    with users_database.open("r", encoding="utf-8") as handle:
        users = json.load(handle)
    if not isinstance(users, dict):
        return {}
    return {
        str(owner_id): str(user.get("username") or owner_id)
        for owner_id, user in users.items()
        if isinstance(user, dict)
    }


def collect_stats(
    database: Path, start: dt.datetime, end: dt.datetime
) -> list[dict[str, object]]:
    with closing(open_read_only(database)) as connection:
        bounds = sequence_bounds(connection, start.timestamp(), end.timestamp())
        if bounds is None:
            return []
        start_sequence, end_sequence = bounds
        rows = connection.execute(
            """
            SELECT
                owner_id,
                COUNT(*) AS total_count,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_count,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed_count,
                SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled_count
            FROM scheduler_jobs
            WHERE sequence >= ?
              AND sequence < ?
              AND submitted_at >= ?
              AND submitted_at < ?
              AND status IN ('completed', 'failed', 'cancelled')
            GROUP BY owner_id
            ORDER BY total_count DESC, owner_id
            """,
            (
                start_sequence,
                end_sequence,
                start.timestamp(),
                end.timestamp(),
            ),
        ).fetchall()
    return [dict(row) for row in rows]


def write_csv(
    destination: Path, rows: list[dict[str, object]], usernames: dict[str, str]
) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ["用户", "发起总数", "成功 completed", "失败 failed", "cancelled"]
            )
            for row in rows:
                owner_id = str(row["owner_id"])
                writer.writerow(
                    [
                        usernames.get(owner_id, owner_id),
                        row["total_count"],
                        row["completed_count"],
                        row["failed_count"],
                        row["cancelled_count"],
                    ]
                )
        os.replace(temporary_name, destination)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export previous-week completed/failed/cancelled prompt counts. "
            "worker_lost is completely excluded."
        )
    )
    parser.add_argument("--database", help="scheduler.sqlite3 path")
    parser.add_argument("--users", help="users_db.json path; defaults beside database")
    parser.add_argument(
        "--output-dir",
        default=os.fspath(Path(__file__).resolve().parent / "reports"),
        help="CSV output directory (default: reports beside this script)",
    )
    parser.add_argument(
        "--server",
        default=socket.gethostname(),
        help="short server label used in the output filename",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    database = find_database(args.database)
    users_database = (
        Path(args.users).expanduser().resolve()
        if args.users
        else database.with_name("users_db.json")
    )
    start, end = previous_week()
    rows = collect_stats(database, start, end)
    usernames = load_usernames(users_database)
    safe_server = "".join(
        character if character.isalnum() or character in "-_" else "_"
        for character in args.server
    ).strip("_") or "server"
    destination = Path(args.output_dir).expanduser().resolve() / (
        f"weekly_prompt_stats_{safe_server}_{start:%Y%m%d}_{end:%Y%m%d}.csv"
    )
    write_csv(destination, rows, usernames)
    print(f"period: {start.isoformat()} <= submitted_at < {end.isoformat()}")
    print("statuses: completed, failed, cancelled (worker_lost excluded)")
    print(f"users: {len(rows)}")
    print(f"output: {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
