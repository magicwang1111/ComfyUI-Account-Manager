"""Read-only reports over the monitor's small task index, never workflow payloads."""

import base64
import json
import math
import time
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .diagnostics import MESSAGE_STATES, REASONS, STATES, TERMINAL
from .source import MAX_TIMESTAMP, safe_job_times

ATTRIBUTION = "归属账号，实际操作者未记录。执行端口仅为调度库最新可确认值，不代表完整执行路径。"


class P95:
    def __init__(self):
        self.values = []

    def step(self, value):
        if value is not None and math.isfinite(value) and value >= 0:
            self.values.append(value)

    def finalize(self):
        if not self.values:
            return None
        self.values.sort()
        return self.values[math.ceil(len(self.values) * 0.95) - 1]


def number(value, name):
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise ValueError(f"invalid_{name}") from None
    if not math.isfinite(result) or result < 0 or result > MAX_TIMESTAMP:
        raise ValueError(f"invalid_{name}")
    return result


def integer(value, name, low, high):
    try:
        result = int(value)
    except (ValueError, TypeError):
        raise ValueError(f"invalid_{name}") from None
    if str(result) != str(value) or not low <= result <= high:
        raise ValueError(f"invalid_{name}")
    return result


def time_range(params, defaults=False):
    end = number(params.get("to", time.time()), "to") if defaults or params.get("to") is not None else None
    start_value = params.get("from", (end - 86400) if end is not None else None)
    start = number(start_value, "from") if defaults or params.get("from") is not None else None
    if start is not None and end is not None and start >= end:
        raise ValueError("invalid_time_range")
    return start, end


def _duration(row, end):
    start = row.get("submitted_at")
    value = row.get(end)
    if start is None or value is None:
        return None
    delta = value - start
    return delta if math.isfinite(delta) and delta >= 0 else None


def account_display(uid, accounts):
    """Resolve a report label only. Never alias the owner used by queries or auth."""
    account = accounts.get(uid)
    if account:
        return account.get('username', uid)
    if isinstance(uid, str) and uid.startswith('editor:'):
        owner = uid.removeprefix('editor:')
        admin = accounts.get(owner)
        if (owner and not owner.startswith('editor:') and admin and admin.get('admin') is True
                and admin.get('username')):
            return f"{admin['username']}（画布）"
    return None


def owner_label(uid, accounts):
    if uid.startswith('legacy-'):
        name, _, tag = uid[7:].rpartition('-')
        return '历史 · ' + (name if name and name != '匿名' else tag[:8]), False
    name = account_display(uid, accounts)
    return (name, False) if name is not None else (f'已删除 · {uid}', True)


# Derive from validated pool codes only. Old unknown rows never acquire a guessed order status.
def failure_context(code):
    if code in ('wantotal','refvideo','refaudio','refimages','promptlimit','happyedit','wanmissing','wanres',
                'tensorlimit','localmedia','localparam','localfile','klingrefs','klingframe','klingprompt','seededit','imagecount','agentprompt','asraudio'):
        return '提交前校验', '本次节点调用未提交', '修正输入后运行'
    if code in ('received','persist'):
        return '结果交付', '已返回结果', '优先恢复已有结果'
    if code=='arkpoll':
        return '轮询', '已受理', '查询原任务'
    if code=='arkcreate':
        return '创建任务', '受理状态不明', '先核对原任务，避免重复提交'
    if code in ('noaudio','setup','segments','reference','capability','imm','ims','history','merge','localerror'):
        return '节点处理', '无受理结论', '检查节点配置和输入'
    stage = {'unconfirmed':'提交状态核实','result':'结果取回','upload':'素材上传','media':'素材处理',
             'request':'请求校验','response':'服务响应','editduration':'请求校验','arkratio':'请求校验',
             'arkmode':'请求校验','arkparam':'请求校验','auth':'接口认证','permission':'权限',
             'quota':'服务额度','rate':'限流','dns':'域名解析','tls':'安全连接','network':'网络连接',
             'timeout':'网络超时'}.get(code,'服务审核' if (code or '').startswith('ark') else '待核实')
    return stage, '受理状态不明', '优先取回原结果' if code=='result' else '先核对原任务，避免重复提交'


def present(row, accounts, detail=False):
    row = safe_job_times(dict(row))
    row["request_source"] = row.get("request_source") or "unknown"
    uid = row["owner_id"]
    name, deleted = owner_label(uid, accounts)
    row.update(username=name, deleted_user=deleted, queue_seconds=_duration(row, "started_at"),
               total_seconds=_duration(row, "finished_at") if row.get("status") in TERMINAL else None,
               attribution_note=ATTRIBUTION)
    message = row.pop("error_message", None)
    row["error_preview"] = message[:240] + ("…" if len(message) > 240 else "") if message else None
    row["message_note"] = MESSAGE_STATES.get(row.get("message_state"))
    if detail:
        row["error_message"] = message
        if row.get('status')=='failed' and row.get('diagnostic_source')=='scheduler_jobs.error:pool.v1':
            row['failure_stage'],row['submission_status'],row['retry_advice'] = failure_context(row.get('error_code'))
    return row


VALID_SUBMIT = f"submitted_at BETWEEN 0 AND {MAX_TIMESTAMP}"
VALID_QUEUE = f"{VALID_SUBMIT} AND started_at BETWEEN submitted_at AND {MAX_TIMESTAMP}"
VALID_DURATION = f"{VALID_SUBMIT} AND finished_at BETWEEN submitted_at AND {MAX_TIMESTAMP}"
QUEUE = f"CASE WHEN invalid_queue_time=0 AND {VALID_QUEUE} THEN started_at-submitted_at END"
DURATION = f"CASE WHEN invalid_duration_time=0 AND status IN ('completed','failed','cancelled','worker_lost') AND {VALID_DURATION} THEN finished_at-submitted_at END"
AGGREGATES = f"""
    COUNT(*) AS submitted,
    SUM(status='completed') AS completed, SUM(status='failed') AS failed,
    SUM(status='cancelled') AS cancelled, SUM(status='worker_lost') AS worker_lost,
    AVG({QUEUE}) AS queue_avg, p95({QUEUE}) AS queue_p95,
    AVG({DURATION}) AS duration_avg, p95({DURATION}) AS duration_p95,
    COUNT({QUEUE}) AS queue_samples, COUNT({DURATION}) AS duration_samples,
    SUM(invalid_queue_time OR (started_at IS NOT NULL AND NOT ({VALID_QUEUE}))) AS invalid_queue_samples,
    SUM(status IN ('completed','failed','cancelled','worker_lost') AND
        (invalid_duration_time OR finished_at IS NULL OR NOT ({VALID_DURATION}))) AS invalid_duration_samples
"""


def aggregate_result(row):
    result = dict(row)
    for key in ("submitted", "completed", "failed", "cancelled", "worker_lost", "queue_samples", "duration_samples", "invalid_queue_samples", "invalid_duration_samples"):
        result[key] = result.get(key) or 0
    denominator = result["completed"] + result["failed"] + result["worker_lost"]
    result["success_rate"] = result["completed"] / denominator if denominator else None
    return result


def _cohort_filter(params):
    start, end = time_range(params)
    terms, args = [], []
    if start is not None:
        terms.append("submitted_at>=?")
        args.append(start)
    if end is not None:
        terms.append("submitted_at<?")
        args.append(end)
    if params.get("owner_id") is not None:
        terms.append("owner_id=?")
        args.append(str(params["owner_id"]))
    return " AND ".join(terms) or "1", args


def job_filter(params):
    terms, args = [], []
    basis = params.get("time_basis", "submitted")
    if basis not in ("submitted", "finished"):
        raise ValueError("invalid_time_basis")
    column = "submitted_at" if basis == "submitted" else "finished_at"
    start, end = time_range(params)
    if start is not None:
        terms.append(f"{column}>=?")
        args.append(start)
    if end is not None:
        terms.append(f"{column}<?")
        args.append(end)
    for key in ("owner_id", "prompt_id"):
        if params.get(key) is not None:
            value = str(params[key])
            if len(value) > 256:
                raise ValueError(f"invalid_{key}")
            terms.append(f"{key}=?")
            args.append(value)
    if params.get("request_source"):
        if params["request_source"] not in ("web", "api", "internal", "unknown"):
            raise ValueError("invalid_request_source")
        terms.append("COALESCE(request_source,'unknown')=?")
        args.append(params["request_source"])
    for key in ("ingress_port", "worker_port"):
        if params.get(key) not in (None, ""):
            terms.append(f"{key}=?")
            args.append(integer(params[key], key, 1, 65535))
    if params.get("reason_code"):
        if params["reason_code"] not in REASONS:
            raise ValueError("invalid_reason_code")
        terms.append("reason_code=?")
        args.append(params["reason_code"])
    status = params.get("status")
    if status:
        statuses = TERMINAL if status == "terminal" else ("failed", "worker_lost") if status == "abnormal" else str(status).split(",")
        if any(s not in STATES for s in statuses):
            raise ValueError("invalid_status")
        terms.append("status IN (" + ",".join("?" for _ in statuses) + ")")
        args.extend(statuses)
    return " AND ".join(terms) or "1", args, column


def _cursor(value):
    try:
        if len(value) > 2048:
            raise ValueError
        decoded = json.loads(base64.urlsafe_b64decode(value.encode("ascii")))
        if not isinstance(decoded, list) or len(decoded) != 3 or decoded[0] not in ("submitted_at", "finished_at"):
            raise ValueError
        if decoded[1] is not None:
            decoded[1] = number(decoded[1], "cursor")
        if not isinstance(decoded[2], str) or len(decoded[2]) > 256:
            raise ValueError
        return decoded
    except (ValueError, TypeError, UnicodeError):
        raise ValueError("invalid_cursor") from None


class Reports:
    def __init__(self, store):
        self.store = store

    def connect(self):
        db = self.store.connect()
        db.execute("PRAGMA query_only=ON")
        # One report must not mix a late correction before/after its COUNT,
        # rows, cohort and throughput queries. Closing ends this WAL snapshot.
        db.execute("BEGIN")
        db.create_aggregate("p95", 1, P95)
        # Bound reports in addition to HTTP worker deadlines. A cancelled HTTP
        # future alone cannot stop a running SQLite query in another thread.
        deadline = time.monotonic() + 8
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        return db

    def jobs(self, params, accounts):
        limit = integer(params.get("limit", 50), "limit", 1, 200)
        where, args, column = job_filter(params)
        with closing(self.connect()) as db:
            total = db.execute("SELECT COUNT(*) FROM jobs WHERE " + where, args).fetchone()[0]
            failures = []
            if params.get('status') in ('abnormal','failed') or params.get('reason_code'):
                failures = [dict(item) for item in db.execute(
                    f"SELECT node_type,reason_code,error_code,COUNT(*) AS failures FROM jobs WHERE {where} "
                    "AND status='failed' GROUP BY node_type,reason_code,error_code "
                    "ORDER BY failures DESC,node_type,reason_code,error_code LIMIT 30",args)]
            truncations = []
            if params.get("reason_code") == "response_truncated":
                truncations = [dict(row) for row in db.execute(
                    f"SELECT response_model,worker_port,COUNT(*) AS failures FROM jobs WHERE {where} "
                    "GROUP BY response_model,worker_port ORDER BY failures DESC,response_model,worker_port", args)]
            cursor = params.get("cursor")
            if cursor:
                cursor_column, value, prompt_id = _cursor(cursor)
                if cursor_column != column:
                    raise ValueError("invalid_cursor_basis")
                if value is None:
                    where += f" AND ({column} IS NULL AND prompt_id<?)"
                    args.append(prompt_id)
                else:
                    where += f" AND ({column}<? OR ({column}=? AND prompt_id<?) OR {column} IS NULL)"
                    args.extend((value, value, prompt_id))
            # Multiple terminal states otherwise tempt SQLite into scanning all
            # status groups and sorting the entire history for a 20-row homepage.
            index = " INDEXED BY jobs_owner_finished" if column == "finished_at" and params.get("owner_id") is not None else " INDEXED BY jobs_finished" if column == "finished_at" else ""
            rows = [dict(row) for row in db.execute(
                f"SELECT * FROM jobs{index} WHERE {where} ORDER BY {column} DESC,prompt_id DESC LIMIT ?", (*args, limit + 1))]
        next_cursor = None
        if len(rows) > limit:
            row = rows[limit - 1]
            next_cursor = base64.urlsafe_b64encode(json.dumps([column, row[column], row["prompt_id"]], separators=(",", ":")).encode()).decode()
        return {"items": [present(row, accounts) for row in rows[:limit]], "total": total, "next_cursor": next_cursor, "truncations": truncations, "failure_groups": failures,
                "time_basis": params.get("time_basis", "submitted")}

    def job(self, prompt_id, accounts):
        with closing(self.connect()) as db:
            row = db.execute("SELECT * FROM jobs WHERE prompt_id=?", (prompt_id,)).fetchone()
        return present(row, accounts, detail=True) if row else None

    def users(self, params, accounts, occupancy=None):
        limit = integer(params.get("limit", 50), "limit", 1, 200)
        page = integer(params.get("page", 1), "page", 1, 1000000)
        sort = params.get("sort", "submitted")
        allowed = {"username", "owner_id", "submitted", "completed", "failed", "cancelled", "worker_lost", "queued", "running", "waiting", "success_rate", "queue_avg", "queue_p95", "duration_avg", "duration_p95", "last_run_at", "occupancy_seconds"}
        if sort not in allowed or params.get("direction", "desc") not in ("asc", "desc"):
            raise ValueError("invalid_sort")
        where, args = _cohort_filter(params)
        with closing(self.connect()) as db:
            rows = {row["owner_id"]: aggregate_result(row) for row in db.execute(
                f"SELECT owner_id,{AGGREGATES} FROM jobs WHERE {where} GROUP BY owner_id", args)}
            owners = set(accounts) | {row[0] for row in db.execute("SELECT DISTINCT owner_id FROM jobs")}
            active = {row["owner_id"]: dict(row) for row in db.execute(
                "SELECT owner_id,SUM(status='queued') AS queued,SUM(status='running') AS running,SUM(status='waiting') AS waiting "
                "FROM jobs WHERE status IN ('queued','running','waiting') AND source_missing=0 GROUP BY owner_id")}
            latest, abnormal = {}, {}
            # One indexed scan per result set, not one query per user or source access.
            for target, condition in ((latest, "status IN ('completed','failed','cancelled','worker_lost')"), (abnormal, "status IN ('failed','worker_lost')")):
                for row in db.execute(f"""
                    SELECT j.* FROM jobs j JOIN (
                        SELECT owner_id,MAX(finished_at) AS finish FROM jobs WHERE {condition} GROUP BY owner_id
                    ) newest ON j.owner_id=newest.owner_id AND j.finished_at=newest.finish
                    WHERE j.{condition} ORDER BY j.prompt_id DESC
                """):
                    target.setdefault(row["owner_id"], present(row, accounts))
        result = []
        empty = {"submitted": 0, "completed": 0, "failed": 0, "cancelled": 0, "worker_lost": 0,
                 "success_rate": None, "queue_avg": None, "queue_p95": None, "duration_avg": None, "duration_p95": None,
                 "queue_samples": 0, "duration_samples": 0, "invalid_queue_samples": 0, "invalid_duration_samples": 0}
        search = str(params.get("search", "")).casefold()
        for uid in owners:
            if params.get("owner_id") is not None and uid != params["owner_id"]:
                continue
            name, deleted = owner_label(uid, accounts)
            if search and search not in str(name).casefold() and search not in uid.casefold():
                continue
            row = {**empty, **rows.get(uid, {}), "owner_id": uid, "username": name, "deleted_user": deleted}
            row.update({key: active.get(uid, {}).get(key, 0) for key in ("queued", "running", "waiting")})
            row.update(last_job=latest.get(uid), last_abnormal=abnormal.get(uid),
                       last_run_at=latest.get(uid, {}).get("finished_at"),
                       occupancy_seconds=occupancy.get(uid, 0) if occupancy is not None else None)
            result.append(row)
        # Stable secondary key; null statistics always follow known values.
        known = [row for row in result if row.get(sort) is not None]
        unknown = [row for row in result if row.get(sort) is None]
        known.sort(key=lambda row: row["owner_id"])
        known.sort(key=lambda row: row[sort], reverse=params.get("direction", "desc") == "desc")
        unknown.sort(key=lambda row: row["owner_id"])
        result = known + unknown
        return {"items": result[(page - 1) * limit:page * limit], "total": len(result), "page": page,
                "result_basis": "submitted", "current_counts_basis": "latest_known"}

    def series(self, params, accounts=None):
        start, end = time_range(params, defaults=True)
        grain = params.get("grain", "hour")
        if grain not in ("hour", "day"):
            raise ValueError("invalid_grain")
        try:
            zone = ZoneInfo(params.get("timezone", "Asia/Shanghai"))
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            raise ValueError("invalid_timezone_or_missing_tzdata") from None
        if (end - start) / (3600 if grain == "hour" else 86400) > 1500:
            raise ValueError("too_many_buckets")

        def bucket(value):
            if value is None:
                return None
            dt = datetime.fromtimestamp(value, zone)
            return dt.replace(minute=0, second=0, microsecond=0, **({"hour": 0} if grain == "day" else {})).timestamp()

        buckets = {}
        current = bucket(start)
        while current < end:
            if grain == "hour":
                following = current + 3600
            else:
                following = (datetime.fromtimestamp(current, zone) + timedelta(days=1)).timestamp()
            buckets[current] = {"start": max(current, start), "end": min(following, end), "submitted": 0,
                                "completed": 0, "failed": 0, "cancelled": 0, "worker_lost": 0, "active_users": 0,
                                "queue_avg": None, "queue_p95": None, "duration_avg": None, "duration_p95": None,
                                "queue_samples": 0, "duration_samples": 0}
            current = following
        owner_clause = " AND owner_id=?" if params.get("owner_id") is not None else ""
        args = (start, end, params["owner_id"]) if owner_clause else (start, end)
        # Shanghai has no DST after 1991. For the normal operational date range,
        # integer SQLite arithmetic avoids 200k Python datetime callbacks while
        # preserving exactly the same local buckets. Other zones/historical DST
        # continue to use ZoneInfo below.
        fixed_offset = 28800 if str(zone) == "Asia/Shanghai" and start >= 694224000 else 0 if str(zone) in ("UTC", "Etc/UTC") else None
        step = 3600 if grain == "hour" else 86400

        def bucket_sql(column):
            return f"(CAST(({column}+{fixed_offset})/{step} AS INTEGER)*{step}-{fixed_offset})" if fixed_offset is not None else f"bucket({column})"

        with closing(self.connect()) as db:
            db.create_function("bucket", 1, bucket, deterministic=True)
            cohort = aggregate_result(db.execute(
                f"SELECT {AGGREGATES},COUNT(DISTINCT owner_id) AS active_users FROM jobs WHERE submitted_at>=? AND submitted_at<?{owner_clause}", args).fetchone())
            for row in db.execute(
                f"SELECT {bucket_sql('submitted_at')} AS bucket,{AGGREGATES},COUNT(DISTINCT owner_id) AS active_users "
                f"FROM jobs WHERE submitted_at>=? AND submitted_at<?{owner_clause} GROUP BY bucket", args):
                values = dict(row)
                key = values.pop("bucket")
                # Result counts in the plot are completion throughput, not cohort results.
                for status in TERMINAL:
                    values.pop(status, None)
                buckets[key].update(values)
            throughput = dict.fromkeys(TERMINAL, 0)
            for row in db.execute(
                f"SELECT {bucket_sql('finished_at')} AS bucket,status,COUNT(*) AS n FROM jobs "
                f"WHERE finished_at>=? AND finished_at<? AND status IN ('completed','failed','cancelled','worker_lost'){owner_clause} GROUP BY bucket,status", args):
                buckets[row["bucket"]][row["status"]] = row["n"]
                throughput[row["status"]] += row["n"]
        summary = {**cohort, **throughput, "cohort_completed": cohort["completed"], "cohort_failed": cohort["failed"],
                   "cohort_cancelled": cohort["cancelled"], "cohort_worker_lost": cohort["worker_lost"]}
        return {"buckets": list(buckets.values()), "summary": summary, "cohort": cohort,
                "timezone": str(zone), "from": start, "to": end, "grain": grain,
                "result_basis": "finished", "duration_basis": "submitted"}
