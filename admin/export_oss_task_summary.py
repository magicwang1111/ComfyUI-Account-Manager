#!/usr/bin/env python3
"""Export last calendar week's task status and uploaded OSS public URLs."""

from __future__ import annotations

import argparse
import ast
import csv
import datetime as dt
import json
import os
import re
import socket
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo


TIMEZONE = ZoneInfo("Asia/Shanghai")
DEFAULT_BASES = (
    Path("/root/autodl-tmp/ComfyUI/custom_nodes/ComfyUI-Account-Manager"),
    Path("/mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager"),
)
DATABASE_FILENAMES = ("scheduler.sqlite3", "history.sqlite3", "users_db.json")


def find_default_base(bases: tuple[Path, ...] = DEFAULT_BASES) -> Path:
    for base in bases:
        if all((base / filename).is_file() for filename in DATABASE_FILENAMES):
            return base
    searched = ", ".join(os.fspath(base) for base in bases)
    raise FileNotFoundError(
        f"database files were not found together in any default directory: {searched}"
    )


def server_id(hostname: str | None = None) -> str:
    value = (hostname if hostname is not None else socket.gethostname()).strip()
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")
    return normalized or "unknown-server"


def open_read_only(database: Path) -> sqlite3.Connection:
    uri = f"file:{quote(os.fspath(database), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=15)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA busy_timeout=15000")
    return connection


def load_usernames(users_database: Path) -> dict[str, str]:
    with users_database.open("r", encoding="utf-8") as handle:
        users = json.load(handle)
    return {
        str(owner_id): str(user.get("username") or owner_id)
        for owner_id, user in users.items()
        if isinstance(user, dict)
    }


def previous_week(now: dt.datetime | None = None) -> tuple[dt.datetime, dt.datetime]:
    current = now.astimezone(TIMEZONE) if now else dt.datetime.now(TIMEZONE)
    this_monday = (current - dt.timedelta(days=current.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return this_monday - dt.timedelta(days=7), this_monday


def load_scheduler_jobs(database: Path) -> dict[str, dict[str, object]]:
    with closing(open_read_only(database)) as connection:
        rows = connection.execute(
            "SELECT prompt_id, owner_id, status, submitted_at, error FROM scheduler_jobs"
        ).fetchall()
    return {str(row["prompt_id"]): dict(row) for row in rows}


def load_uploaded_urls(database: Path) -> dict[str, list[str]]:
    with closing(open_read_only(database)) as connection:
        rows = connection.execute(
            """
            SELECT prompt_id, public_url
            FROM scheduler_cloud_artifacts
            WHERE upload_status = 'uploaded'
              AND COALESCE(public_url, '') <> ''
            ORDER BY prompt_id, ordinal, id
            """
        ).fetchall()

    urls: dict[str, list[str]] = {}
    for row in rows:
        prompt_urls = urls.setdefault(str(row["prompt_id"]), [])
        public_url = str(row["public_url"])
        if public_url not in prompt_urls:
            prompt_urls.append(public_url)
    return urls


def parse_history(data: str) -> tuple[float | None, str | None, str | None]:
    item = json.loads(data)
    timestamps = []
    failure_reason = None
    for message in (item.get("status") or {}).get("messages") or []:
        if (
            isinstance(message, list)
            and len(message) > 1
            and isinstance(message[1], dict)
            and isinstance(message[1].get("timestamp"), (int, float))
        ):
            timestamps.append(float(message[1]["timestamp"]) / 1000)
        if (
            isinstance(message, list)
            and len(message) > 1
            and message[0] == "execution_error"
            and isinstance(message[1], dict)
            and isinstance(message[1].get("exception_message"), str)
        ):
            failure_reason = message[1]["exception_message"]
    status = (item.get("status") or {}).get("status_str")
    return min(timestamps) if timestamps else None, status, failure_reason


def scheduler_failure_reason(error: str | None) -> str | None:
    if not error:
        return None
    messages = []
    for line in error.splitlines():
        try:
            message = ast.literal_eval(line)
        except (ValueError, SyntaxError):
            return error
        if not isinstance(message, tuple) or len(message) != 2:
            return error
        if message[0] == "execution_error" and isinstance(message[1], dict):
            reason = message[1].get("exception_message")
            if isinstance(reason, str):
                messages.append(reason)
    return "\n".join(messages) if messages else None


def generation_status(history_status: object, scheduler_status: object) -> str:
    statuses = {
        "completed": "成功",
        "failed": "失败",
        "cancelled": "已取消",
        "worker_lost": "执行中断",
        "running": "运行中",
        "queued": "排队中",
    }
    if scheduler_status in statuses:
        return statuses[scheduler_status]
    if history_status == "error":
        return "失败"
    if history_status == "success":
        return "成功"
    return "未知"


def task_result(status: str, urls: list[str], failure_reason: str | None) -> str:
    lines = [f"生成状态：{status}"]
    if urls:
        lines.append(f"OSS链接：{urls[0]}")
        lines.extend(urls[1:])
    else:
        lines.append("OSS链接：缺失")
    if status in ("失败", "执行中断") and failure_reason is not None:
        lines.extend(("失败原因原文：", failure_reason))
    return "\n".join(lines)


def collect_rows(
    scheduler_database: Path,
    history_database: Path,
    users_database: Path,
    start: dt.datetime,
    end: dt.datetime,
) -> list[dict[str, object]]:
    usernames = load_usernames(users_database)
    jobs = load_scheduler_jobs(scheduler_database)
    uploaded_urls = load_uploaded_urls(scheduler_database)

    with closing(open_read_only(history_database)) as connection:
        history_rows = connection.execute(
            "SELECT prompt_id, owner_id, data FROM history ORDER BY sequence"
        ).fetchall()

    history_by_id = {str(row["prompt_id"]): row for row in history_rows}
    rows = []
    for prompt_id in jobs.keys() | history_by_id.keys():
        job = jobs.get(prompt_id) or {}
        history_row = history_by_id.get(prompt_id)
        owner_id = str(job["owner_id"] if job else history_row["owner_id"])
        history_time, history_status, failure_reason = (
            parse_history(history_row["data"]) if history_row else (None, None, None)
        )
        timestamp = job["submitted_at"] if job else history_time
        if timestamp is None or not start.timestamp() <= float(timestamp) < end.timestamp():
            continue
        task_time = (
            dt.datetime.fromtimestamp(float(timestamp), TIMEZONE).isoformat()
            if timestamp is not None else None
        )
        urls = uploaded_urls.get(prompt_id) or []
        status = generation_status(history_status, job.get("status"))
        if failure_reason is None and status in ("失败", "执行中断"):
            failure_reason = scheduler_failure_reason(job.get("error"))
        rows.append(
            {
                "username": usernames.get(owner_id, owner_id),
                "task_id": prompt_id,
                "task_time": task_time,
                "task_result": task_result(status, urls, failure_reason),
            }
        )

    rows.sort(key=lambda row: (row["task_time"] or "", row["task_id"]), reverse=True)
    return rows


def atomic_text_write(destination: Path, encoding: str, write) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding=encoding, newline="") as handle:
            write(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, destination)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def write_csv(destination: Path, rows: list[dict[str, object]]) -> None:
    def write(handle) -> None:
        writer = csv.writer(handle)
        writer.writerow(["用户名", "任务id", "任务时间", "任务结果（视频/图片）"])
        for row in rows:
            writer.writerow(
                [
                    row["username"],
                    row["task_id"],
                    row["task_time"] or "",
                    row["task_result"],
                ]
            )

    atomic_text_write(destination, "utf-8-sig", write)


def write_json(
    destination: Path,
    rows: list[dict[str, object]],
    start: dt.datetime,
    end: dt.datetime,
) -> None:
    def write(handle) -> None:
        json.dump(
            {
                "exported_at": dt.datetime.now(TIMEZONE).isoformat(),
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
                "task_count": len(rows),
                "tasks_with_oss_urls": sum(
                    "OSS链接：缺失" not in row["task_result"] for row in rows
                ),
                "rows": rows,
            },
            handle,
            ensure_ascii=False,
        )

    atomic_text_write(destination, "utf-8", write)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export the previous Asia/Shanghai calendar week's task status and "
            "uploaded OSS public_url values."
        )
    )
    parser.add_argument(
        "--base",
        help="Account Manager directory; auto-detected on AutoDL when omitted",
    )
    parser.add_argument("--scheduler", help="override scheduler.sqlite3 path")
    parser.add_argument("--history", help="override history.sqlite3 path")
    parser.add_argument("--users", help="override users_db.json path")
    parser.add_argument("--output", help="destination .csv or .json file")
    parser.add_argument(
        "--output-dir",
        help=(
            "default output directory when --output is omitted; defaults to "
            "a reports directory beside this script"
        ),
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    base = Path(args.base).expanduser().resolve() if args.base else find_default_base()
    scheduler_database = Path(args.scheduler or base / "scheduler.sqlite3").expanduser().resolve()
    history_database = Path(args.history or base / "history.sqlite3").expanduser().resolve()
    users_database = Path(args.users or base / "users_db.json").expanduser().resolve()
    start, end = previous_week()
    current_server_id = server_id()
    destination = (
        Path(args.output).expanduser().resolve()
        if args.output
        else (
            Path(args.output_dir).expanduser().resolve()
            if args.output_dir
            else Path(__file__).resolve().parent / "reports"
        )
        / (
            f"comfyui_oss_tasks_{current_server_id}_"
            f"{start:%Y%m%d}_{end:%Y%m%d}.csv"
        )
    )
    rows = collect_rows(
        scheduler_database, history_database, users_database, start, end
    )

    if destination.suffix.lower() == ".csv":
        write_csv(destination, rows)
    elif destination.suffix.lower() == ".json":
        write_json(destination, rows, start, end)
    else:
        raise ValueError("--output must end with .csv or .json")

    print(f"period: {start.isoformat()} <= task_time < {end.isoformat()}")
    print(f"tasks: {len(rows)}")
    print(
        "tasks with OSS URLs: "
        f"{sum('OSS链接：缺失' not in row['task_result'] for row in rows)}"
    )
    print(f"output: {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
