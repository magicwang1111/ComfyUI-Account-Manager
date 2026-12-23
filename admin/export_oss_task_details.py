#!/usr/bin/env python3
"""Export per-result rows with archived input links and model settings."""

from __future__ import annotations

import argparse
import ast
import csv
import datetime as dt
import json
import os
import re
import socket
import sys
import mimetypes
from functools import lru_cache
import sqlite3
import tempfile
from contextlib import closing, ExitStack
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
    return detailed_rows(scheduler_database, rows)



def node_inputs(graph, node):
    return graph.get(node, {}).get('inputs', {})


def node_type(graph, node):
    return graph.get(node, {}).get('class_type', '')


def linked(value, graph):
    return (isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
            and value[0] in graph and isinstance(value[1], int))


def model_node(graph, node):
    if node_type(graph, node).endswith(('Preview Video', 'SaveImage', 'PreviewImage', 'Save Image')):
        inputs = node_inputs(graph, node)
        for key in ('video_url', 'images', 'image'):
            if linked(inputs.get(key), graph):
                return inputs[key][0]
    return node


def settings(graph, node, kinds):
    title = node_type(graph, node)
    data = node_inputs(graph, node)
    def value(*keys):
        for key in keys:
            v = data.get(key)
            if isinstance(v, (str, float, int)) and not isinstance(v, bool) and v != '':
                return str(v)
        return ''
    model = value('model', 'model_name', 'model_version') or title.removeprefix('ComfyUI-')
    duration = value('duration', 'video_duration')
    if re.fullmatch(r'\d+(\.\d+)?', duration):
        duration = int(float(duration) + 0.5)
    elif duration == 'auto':
        duration = '自动'
    resolution = value('output_resolution', 'resolution', 'size', 'size_preset')
    if re.fullmatch(r'\d+[pPkK]', resolution):
        resolution = resolution.lower() if resolution.lower().endswith('p') else resolution.upper()
    if title in ('LoadImage', 'BatchImagesNode', 'PreviewImage', 'SaveImage'):
        return '', '图片预览', '', ''
    if title.startswith('ComfyUI-Nanobanana '):
        model = title.removeprefix('ComfyUI-Nanobanana ')
    if 'Timestamp Concat' in title:
        return '', '视频拼接', '', ''
    if 'Enhance' in title or 'SuperResolution' in title or 'Super Resolution' in title:
        return ('腾讯云 MPS' if 'TencentMPS' in title else model), '超分', duration, resolution
    if title.startswith('Wan '):
        model = 'Wan ' + value('model_version').replace('-prime', ' Prime') if value('model_version') else title
    elif title.startswith('HappyWan'):
        model = model.replace('happywan', 'HappyWan').replace('-prime', ' Prime')
    elif 'Kling' in title:
        match = re.search(r'Kling (\d+(?:\.\d+)?)', title)
        if match:
            model = match.group()
        elif re.fullmatch(r'kling-v[0-9]+(?:-[0-9]+)?', model):
            version = model.removeprefix('kling-v').replace('-', '.')
            model = 'Kling ' + version + ('' if '.' in version else '.0')
    elif 'Seedance' in title:
        match = re.match(r'doubao-seedance-(\d+)-(\d+)(-flash)?(?:-\d+)?$', model)
        if match:
            model = f'Seedance {match[1]}.{match[2]}' + (' Flash' if match[3] else '')
    active = [key for key, v in data.items() if v and 'audio' not in key]
    video = '视频' in kinds or any(re.match(r'(reference_video|base_video|feature_video|video_\d|video_asset)', key) for key in active)
    image = '图片' in kinds or any(re.match(r'(reference_image|image|asset_\d|first_frame)', key) for key in active)
    task = value('reference_task_type', 'omni_reference_task_type')
    if 'Draft2Video' in title or 'Draft-to-Video' in title:
        mode = '草稿转视频'
    elif task in ('edit', 'extend'):
        mode = {'edit':'视频编辑', 'extend':'视频延长'}[task]
    elif 'Text To Video' in title or 'Text2Video' in title:
        mode = '文生视频'
    elif 'last_frame' in active or 'image_tail' in active or 'last_image' in active:
        mode = '首尾帧生视频'
    elif 'first_frame' in active or 'first_image' in active or 'Image2Video' in title:
        mode = '首帧生视频'
    elif 'Asset Model-to-Video' in title:
        mode = '模特资产生视频'
    elif 'Omni-to-Video' in title or 'Multimodal-to-Video' in title:
        mode = '全能参考生视频' if image or video else '文生视频'
    elif 'Video' in title:
        mode = '参考视频生视频' if video else '参考图生视频' if image else '文生视频'
    elif any(word in title.lower() for word in ('banana', 'seedream', 'gpt-image')):
        mode = '图生图' if image else '文生图'
    else:
        mode = ''
    return model, mode, duration, resolution


def reference_url(database, cfg):
    config = database.with_name('config.json')
    if not config.is_file():
        return lambda name: cfg['base_url'].rstrip('/') + '/account_manager/reference/' + name
    cloud = json.loads(config.read_text(encoding='utf-8'))
    prefix = cloud['cloud_oss_prefix'].strip('/') + '/private/references/' + cloud['cloud_server_id']
    bucket = cloud['cloud_oss_bucket']
    client = None
    if os.environ.get('OSS_ACCESS_KEY_ID') and os.environ.get('OSS_ACCESS_KEY_SECRET'):
        import alibabacloud_oss_v2 as oss
        client = oss.Client(oss.Config(region=cloud.get('cloud_oss_region', 'cn-hangzhou'),
            endpoint=cloud['cloud_oss_endpoint'], signature_version='v4',
            credentials_provider=oss.credentials.EnvironmentVariableCredentialsProvider()))

    @lru_cache(maxsize=8192)
    def url(name):
        if not re.fullmatch(r'[a-f0-9]{64}\.[a-z0-9]{1,11}', name):
            raise ValueError('Invalid archived name')
        key = f'{prefix}/{name[:2]}/{name}'
        if client is None:
            return f'oss://{bucket}/{key}'
        req = oss.GetObjectRequest(bucket=bucket, key=key)
        return client.presign(req, expires=dt.timedelta(days=7)).url
    return url


def input_links(graph, node, snapshots, outputs, item=0):
    links = []
    visited = set()
    def visit(key):
        if key in visited:
            return
        visited.add(key)
        refs = snapshots.get((key, item), snapshots.get((key, 0), []))
        links.extend(refs)
        for field, v in node_inputs(graph, key).items():
            if not linked(v, graph):
                continue
            source = v[0]
            if 'Timestamp Concat' in node_type(graph, key) and field.startswith('video_'):
                links.extend(('视频', url) for url in outputs.get(source, []))
            elif not refs and field.startswith(('reference_video', 'video', 'base_video', 'feature_video')):
                previews = [k for k in graph if node_type(graph,k) == 'Video Preprocess Preview'
                            and node_inputs(graph,k).get('video') == v]
                before = len(links)
                visit(source)
                for k in ([] if len(links) > before else [source] + previews):
                    links.extend(('视频', url) for url in outputs.get(k, []))
            else:
                visit(source)
    if node:
        visit(node)
    else:
        for refs in snapshots.values():
            links.extend(refs)
    counts = {}
    lines = []
    for kind, url in dict.fromkeys(links):
        counts[kind] = counts.get(kind, 0) + 1
        lines.append(f'{kind}{counts[kind]}：{url}')
    return '\n'.join(lines), counts


def previous_outputs(db, root):
    # Resolve [output] loaders against the same owner's uploaded artifacts, even after local cleanup.
    index = {}
    for owner, path, url, created in db.execute("""
            SELECT j.owner_id, a.source_path, a.public_url, a.created_at
            FROM scheduler_cloud_artifacts a JOIN scheduler_jobs j ON j.prompt_id=a.prompt_id
            WHERE a.upload_status='uploaded' AND a.public_url<>'' AND a.source_path IS NOT NULL
            ORDER BY a.created_at DESC, a.id DESC"""):
        file = Path(path)
        if file.is_relative_to(root):
            index.setdefault((owner, file.relative_to(root).as_posix()), []).append((created, url))
    return index


def media_kind(name):
    mime = (mimetypes.guess_type(name)[0] or '').split('/')[0]
    return {'video':'视频', 'audio':'音频', 'image':'图片'}.get(mime, '文件')


def detailed_rows(database, rows):
    config = database.with_name('reference_archive.json')
    refs = None
    with closing(open_read_only(database)) as db, ExitStack() as stack:
        if config.is_file():
            cfg = json.loads(config.read_text(encoding='utf-8'))
            refs = stack.enter_context(closing(open_read_only(Path(cfg['root']) / 'references.sqlite3')))
            get_url = reference_url(database, cfg)
        previous = None
        columns = {r[1] for r in db.execute('pragma table_info(scheduler_jobs)')}
        if 'payload' not in columns:
            return rows
        result = []
        for row in rows:
            pid = row['task_id']
            job = db.execute('SELECT payload FROM scheduler_jobs WHERE prompt_id=?', (pid,)).fetchone()
            if not job or not job[0]:
                result.append(row)
                continue
            try:
                payload = json.loads(job[0])
                graph = payload[2] if isinstance(payload, list) else payload.get('prompt')
                if not isinstance(graph, dict):
                    raise ValueError('invalid graph')
            except (ValueError, IndexError, AttributeError, TypeError):
                result.append(row)
                continue
            snapshots, outputs, artifacts = {}, {}, []
            if refs is not None:
                for key, item, name, ready in refs.execute(
                        'SELECT r.node,r.item,r.name,o.ready FROM refs r LEFT JOIN objects o ON o.name=r.name '
                        'WHERE r.prompt=? ORDER BY r.id', (pid,)):
                    kind = media_kind(name)
                    link = get_url(name) if ready else 'OSS上传待完成'
                    snapshots.setdefault((key,item), []).append((kind,link))
            if {'owner_id', 'submitted_at'} <= columns:
                for key in graph:
                    for value in node_inputs(graph, key).values():
                        if not isinstance(value, str) or not value.endswith('[output]'):
                            continue
                        if previous is None:
                            previous = previous_outputs(db, database.absolute().parent.parent.parent / 'output')
                        owner, submitted = db.execute('SELECT owner_id,submitted_at FROM scheduler_jobs WHERE prompt_id=?', (pid,)).fetchone()
                        name = value[:-8].rstrip().replace('\\', '/')
                        for created, url in previous.get((owner, name), ()):
                            if created <= submitted:
                                snapshots.setdefault((key,0), []).append((media_kind(name),url))
                                break
            for path, url in db.execute("""SELECT output_path,public_url FROM scheduler_cloud_artifacts
                    WHERE prompt_id=? AND upload_status='uploaded' AND coalesce(public_url,'')<>''
                    ORDER BY ordinal,id""", (pid,)):
                parts = (path or '').split('/')
                key = parts[1] if len(parts)>1 else ''
                if url not in outputs.setdefault(key, []):
                    outputs[key].append(url)
                    if node_type(graph,key) != 'Video Preprocess Preview':
                        artifacts.append((key, url, int(parts[-1]) if parts[-1].isdigit() else 0))
            if not artifacts:
                candidates = [key for key in graph if node_type(graph,key).endswith('Preview Video')]
                if not candidates:
                    candidates = [key for key in graph if not node_type(graph,key).endswith('Save Image')
                                  and any(x in node_type(graph,key).lower() for x in ('seedream','banana','gpt-image'))]
                if not candidates and outputs and all(node_type(graph,k)=='Video Preprocess Preview' for k in outputs):
                    continue
                artifacts = [(key, None, 0) for key in candidates or ['']]
            for key, url, item in artifacts:
                node = model_node(graph, key)
                status, _, rest = row['task_result'].partition('\n')
                if key.startswith('api_recovery_'):
                    rec = db.execute('SELECT node_id FROM scheduler_api_recovery WHERE prompt_id=? AND id=? AND state=?',
                                     (pid,key.removeprefix('api_recovery_'),'recovered')).fetchone()
                    if rec:
                        node = rec[0]
                        status = '生成状态：成功（API恢复）'
                links, kinds = input_links(graph, node, snapshots, outputs, item)
                model, mode, duration, resolution = settings(graph, node, kinds)
                if not links:
                    links = '无' if mode in ('文生视频','文生图') else '素材链接缺失'
                outcome = status + '\nOSS链接：' + (url or '缺失')
                if '\n失败原因原文：' in rest:
                    outcome += '\n失败原因原文：' + rest.split('\n失败原因原文：',1)[1]
                result.append(dict(row, input_assets=links, model=model, mode=mode, duration=duration,
                                   resolution=resolution, task_result=outcome))
    return result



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
        writer.writerow(["用户名", "任务id", "任务时间", "输入参考资产", "具体模型", "模型模式", "视频时长（秒）", "分辨率", "任务结果（视频/图片）"])
        for row in rows:
            writer.writerow(
                [
                    row["username"],
                    row["task_id"],
                    row["task_time"] or "",
                    *(row.get(field, "") for field in ("input_assets", "model", "mode", "duration", "resolution")),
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
                "task_count": len({r["task_id"] for r in rows}),
                "row_count": len(rows),
                "tasks_with_oss_urls": len({row["task_id"] for row in rows
                                            if "OSS链接：缺失" not in row["task_result"]}),
                "rows": rows,
            },
            handle,
            ensure_ascii=False,
        )

    atomic_text_write(destination, "utf-8", write)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export the previous Asia/Shanghai calendar week as nine-column result details with "
            "private input links, model settings and OSS outputs."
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
            f"{start:%Y%m%d}_{end:%Y%m%d}_detail.csv"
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
    print(f"tasks: {len(set(row['task_id'] for row in rows))}, rows: {len(rows)}")
    print(
        "rows with OSS URLs: "
        f"{sum('OSS链接：缺失' not in row['task_result'] for row in rows)}"
    )
    print(f"output: {destination}")
    return 0


if __name__ == "__main__":
    # Use the managed SDK and credentials only at the installed admin entry point.
    if (Path(__file__).resolve() == Path('/mnt/Comfyui-admin/export_oss_task_details.py')
            and not os.environ.get('OSS_ACCESS_KEY_ID') and not os.environ.get('AM_REPORT_BOOTSTRAPPED')
            and not any(arg.startswith(('--base', '--scheduler', '--users', '--history')) for arg in sys.argv[1:])):
        os.execv('/bin/bash', ['bash', '-c', 'set -e; umask 077; source /mnt/Comfyui-admin/oss.env; '
                 'export AM_REPORT_BOOTSTRAPPED=1; exec /mnt/miniconda/envs/comfyui/bin/python -B "$@"',
                 'report', *sys.argv])
    raise SystemExit(main())
