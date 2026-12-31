"""Read-only, bounded projections of the existing shared scheduler database."""

import hashlib
import json
import math
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .diagnostics import MAX_ERROR, MAX_ERROR_RECORD, STATES, TERMINAL, cloud_evidence, diagnose

REQUIRED = ("sequence", "prompt_id", "owner_id", "status", "submitted_at")
OPTIONAL = ("request_source", "retry_source", "ingress_port", "worker_port", "started_at", "finished_at", "wait_round", "heartbeat_at")
MAX_TIMESTAMP = 253402128000  # Keeps local-time day arithmetic below datetime's year limit.


def safe_timestamp(value):
    return value if isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= MAX_TIMESTAMP else None


def safe_job_times(raw):
    row = dict(raw)
    submitted = safe_timestamp(raw.get("submitted_at"))
    started = safe_timestamp(raw.get("started_at"))
    finished = safe_timestamp(raw.get("finished_at"))
    row["invalid_queue_time"] = int(bool(raw.get("invalid_queue_time")) or submitted is None or
        raw.get("started_at") is not None and (started is None or started < submitted))
    row["invalid_duration_time"] = int(bool(raw.get("invalid_duration_time")) or submitted is None or
        raw.get("finished_at") is not None and (finished is None or finished < submitted) or
        raw.get("status") in TERMINAL and finished is None)
    row.update(submitted_at=submitted, started_at=started, finished_at=finished)
    if "heartbeat_at" in row:
        row["heartbeat_at"] = safe_timestamp(row["heartbeat_at"])
    return row


class SourceError(RuntimeError):
    pass


class Source:
    def __init__(self, path, history=None):
        self.path = Path(path).resolve()
        self.history_path = Path(history).resolve() if history else self.path.with_name("history.sqlite3")
        self._history = None
        self._keeper = None
        self._keeper_identity = None

    def keep_open(self):
        """Sync-thread idle read-only handle; retains WAL without a read transaction.

        Short-lived producers may remove WAL sidecars on their last close.
        A strictly read-only service cannot recreate them during that gap.
        Keeping this handle open prevents that last-close race, while allowing
        writers to checkpoint/truncate normally. Retry on the next sync tick
        if sidecars were already absent. Never use immutable=1 for a live DB.
        """
        identity = self.identity()
        if self._keeper is not None and self._keeper_identity == identity:
            return
        self.close()
        keeper = self.connect()
        try:
            with closing(keeper.execute('SELECT rootpage FROM sqlite_master LIMIT 1')) as statement:
                statement.fetchall()
        except Exception:
            keeper.close()
            raise
        self._keeper, self._keeper_identity = keeper, identity

    def close(self):
        """Called on the same serialized sync thread that opened the keeper."""
        if self._keeper is not None:
            self._keeper.close()
            self._keeper = None
            self._keeper_identity = None
        if self._history is not None:
            self._history.close()
            self._history = None

    def keep_history_open(self):
        if self._history is None:
            self._history = Source(self.history_path)
        self._history.keep_open()

    def identity(self):
        stat = self.path.stat()
        # No credentials or user-specific path is exposed in API sync metadata.
        name = hashlib.sha256(os.path.normcase(str(self.path)).encode()).hexdigest()
        return f"{name}:{stat.st_dev}:{stat.st_ino}"

    def connect(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=0.25)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + 8
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        return db

    @staticmethod
    def columns(db, table):
        if table not in ("scheduler_jobs", "scheduler_workers", "scheduler_cloud_calls", "scheduler_draining_workers"):
            raise ValueError("Unknown source table")
        return {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}

    def projection(self, db, errors=False):
        columns = self.columns(db, "scheduler_jobs")
        missing = set(REQUIRED) - columns
        if missing:
            raise SourceError("missing_columns:" + ",".join(sorted(missing)))
        parts = list(REQUIRED)
        parts += [name if name in columns else f"NULL AS {name}" for name in OPTIONAL]
        parts += ["CASE WHEN disk_wait IS NOT NULL AND disk_wait != '' THEN 1 ELSE 0 END AS disk_wait" if "disk_wait" in columns else "0 AS disk_wait"]
        if errors:
            parts += [f"CASE WHEN status='failed' THEN substr(error,1,{MAX_ERROR_RECORD + 1}) END AS diagnostic_error" if "error" in columns else "NULL AS diagnostic_error"]
        return ",".join(parts)

    def rows(self, db, where, params=(), order="sequence ASC", limit=200):
        # where/order are constructed only by internal sync code, never HTTP input.
        sql = f"SELECT {self.projection(db, errors=True)} FROM scheduler_jobs WHERE {where} ORDER BY {order} LIMIT ?"
        return [safe_job_times(dict(row)) for row in db.execute(sql, (*params, int(limit)))]

    def by_ids(self, db, ids):
        if not ids:
            return []
        return self.rows(db, "prompt_id IN (" + ",".join("?" for _ in ids) + ")", tuple(ids), limit=len(ids))

    def diagnose_rows(self, rows):
        """One bounded history lookup per sync batch, never on a page request."""
        pending = {}
        for row in rows:
            result = diagnose(row["status"], row.get("diagnostic_error"), row.get("wait_round") or 0, context=row)
            row["diagnostic"] = result
            if row["status"] == "failed" and row.get("ingress_port") == 443 and row.get("request_source") in ("web", "api"):
                raw = row.get("diagnostic_error")
                if type(raw) is str and len(raw) <= 512 and raw.startswith('pool.v1 '):
                    try:
                        evidence = json.loads(raw[8:])
                    except (ValueError, RecursionError):
                        evidence = None
                    if type(evidence) is dict and evidence.get('job') == row['prompt_id']:
                        from .canvas_tracking import failure_fields
                        result.update(failure_fields(evidence), diagnostic_source='scheduler_jobs.error:pool.v1')
                        continue
            if row["status"] == "failed" and row.get("history_check", True) and not result["error_message"] and result["message_state"] != "hidden":
                pending[row["prompt_id"]] = row
        if not pending:
            return
        try:
            self.keep_history_open()
            with closing(self._history.connect()) as db:
                # Project only event evidence; workflow, outputs and traceback never
                # cross this read boundary. json_valid isolates corrupt old rows.
                marks = ','.join('?' for _ in pending)
                found = db.execute(f"""
                    SELECT prompt_id,owner_id,json_valid(data) AS valid,
                        CASE WHEN json_valid(data) THEN json_extract(data,'$.status.status_str') END AS state,
                        CASE WHEN json_valid(data) THEN (
                            SELECT json_group_array(json_object(
                                'prompt_id',substr(json_extract(event,'$[1].prompt_id'),1,256),
                                'timestamp',json_extract(event,'$[1].timestamp'),
                                'node_id',substr(json_extract(event,'$[1].node_id'),1,64),
                                'node_type',substr(json_extract(event,'$[1].node_type'),1,160),
                                'exception_type',substr(json_extract(event,'$[1].exception_type'),1,160),
                                'exception_message',substr(json_extract(event,'$[1].exception_message'),1,{MAX_ERROR + 1}),
                                'status_code',substr(json_extract(event,'$[1].status_code'),1,8),
                                'error_code',substr(json_extract(event,'$[1].error_code'),1,64),
                                'code',substr(json_extract(event,'$[1].code'),1,64),
                                'internal_name',substr(json_extract(event,'$[1].internal_name'),1,64),
                                'finishReason',substr(coalesce(json_extract(event,'$[1].finishReason'),json_extract(event,'$[1].finish_reason')),1,64),
                                'blockReason',substr(json_extract(event,'$[1].blockReason'),1,64),
                                'provider',substr(json_extract(event,'$[1].provider'),1,32)))
                            FROM (SELECT value AS event FROM json_each(data,'$.status.messages')
                                WHERE type='array' AND json_extract(CASE WHEN type='array' THEN value ELSE '[]' END,'$[0]')='execution_error'
                                LIMIT 33)
                        ) END AS events
                    FROM history WHERE prompt_id IN ({marks})
                """, tuple(pending)).fetchall()
            found = {entry["prompt_id"]: entry for entry in found}
            for prompt_id, row in pending.items():
                entry = found.get(prompt_id)
                if entry is None:
                    state = "missing"
                elif entry["owner_id"] != row["owner_id"]:
                    state = "conflicting"
                elif not entry["valid"]:
                    state = "invalid"
                elif entry["state"] != "error":
                    state = "conflicting"
                else:
                    result = diagnose("failed", context=row, events=json.loads(entry["events"] or '[]'),
                                      source="history.status.messages:execution_error")
                    if result["error_message"] or result["message_state"] == "hidden":
                        row["diagnostic"] = result
                        continue
                    state = result["message_state"]
                if row["diagnostic"]["message_state"] != "conflicting" and not (
                        state == "missing" and row["diagnostic"]["message_state"] in ("invalid", "oversized")):
                    row["diagnostic"]["message_state"] = state
        except (OSError, sqlite3.DatabaseError):
            for row in pending.values():
                if row["diagnostic"]["message_state"] != "conflicting":
                    row["diagnostic"]["message_state"] = "unavailable"

    def snapshot(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            projection = self.projection(db)
            columns = self.columns(db, "scheduler_workers")
            required = {"port", "pid", "active_prompt_id", "last_heartbeat"}
            if required - columns:
                raise SourceError("missing_columns:" + ",".join(sorted(required - columns)))
            fields = "port,pid,active_prompt_id,last_heartbeat"
            for column in ("quarantine_reason", "worker_epoch", "registered_at", "claim_id"):
                if column in columns:
                    fields += "," + column
            workers = [dict(row) for row in db.execute(f"SELECT {fields} FROM scheduler_workers")]
            if any(safe_timestamp(row["last_heartbeat"]) is None for row in workers):
                raise SourceError("invalid_source_timestamps")
            draining_columns = self.columns(db, "scheduler_draining_workers")
            draining = []
            if draining_columns:
                try:
                    draining = [int(row[0]) for row in db.execute("SELECT port FROM scheduler_draining_workers")]
                except sqlite3.DatabaseError:
                    draining = None
            counts = dict.fromkeys(STATES, 0)
            for row in db.execute("SELECT status,COUNT(*) FROM scheduler_jobs GROUP BY status"):
                if row[0] in counts:
                    counts[row[0]] = row[1]
            jobs = []
            active_order = "priority,sequence" if "priority" in self.columns(db, "scheduler_jobs") else "sequence"
            # Workers' current tasks must not disappear behind a large backlog.
            # Separate status-index scans avoid sorting every queued large row.
            for status in ("running", "queued", "waiting"):
                remaining = 5001 - len(jobs)
                if remaining <= 0:
                    break
                jobs.extend(safe_job_times(dict(row)) for row in db.execute(
                    f"SELECT {projection} FROM scheduler_jobs WHERE status=? ORDER BY {active_order} LIMIT ?",
                    (status, remaining)))
            partial = len(jobs) > 5000
            jobs = jobs[:5000]
            db.execute("COMMIT")
        return {"workers": workers, "draining": draining, "jobs": jobs, "counts": counts, "partial": partial}

    def cancellation_details(self, prompt_id, owner_id):
        with closing(self.connect()) as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            requests, recovery = [], []
            if 'scheduler_cancel_requests' in tables:
                requests = [dict(r) for r in db.execute("""SELECT actor_id,is_admin,requested_at,route,peer,
                    ingress_port,worker_port,previous_status FROM scheduler_cancel_requests
                    WHERE prompt_id=? AND owner_id=? ORDER BY sequence DESC LIMIT 100""", (prompt_id, owner_id))]
            if 'scheduler_api_recovery' in tables:
                recovery = [dict(r) for r in db.execute("""SELECT r.node_id,r.provider,r.task_id,r.state
                    FROM scheduler_api_recovery r JOIN scheduler_jobs j USING(prompt_id)
                    WHERE r.prompt_id=? AND j.owner_id=? ORDER BY r.created_at LIMIT 100""", (prompt_id, owner_id))]
            return {'cancel_requests': requests, 'api_recovery': recovery}

    def provider_audit(self, prompt_id, owner_id):
        from .provider_evidence import evidence
        with closing(self.connect()) as db:
            rows = db.execute("""SELECT a.recorded_at,a.method,a.response_status,a.repeat_count,
                        substr(a.response_body,1,4096),a.error FROM scheduler_api_logs a
                        JOIN scheduler_jobs j ON j.prompt_id=a.prompt_id
                        WHERE a.prompt_id=? AND j.owner_id=? AND a.client='am114.v1'
                        ORDER BY a.sequence DESC LIMIT 100""", (prompt_id,owner_id)).fetchall()
        result = []
        for stamp, method, status, repeats, body, error in rows:
            try:
                item = evidence(json.loads(body))
            except (ValueError, TypeError, AttributeError, RecursionError):
                continue
            item.update(recorded_at=safe_timestamp(stamp), method=method, http=status, repeats=repeats)
            if error and status is None:
                item['transport'] = error
            result.append(item)
        return result

    def cloud_calls(self, prompt_id, owner_id):
        with closing(self.connect()) as db:
            columns = self.columns(db, "scheduler_cloud_calls")
            if not columns:
                return []
            required = {"prompt_id", "owner_id", "node_id", "provider", "state"}
            if required - columns:
                raise SourceError("cloud_schema_unavailable")
            provider_state = "provider_state" if "provider_state" in columns else "NULL AS provider_state"
            rows = db.execute(f"SELECT node_id,provider,state,{provider_state} FROM scheduler_cloud_calls "
                              "WHERE prompt_id=? AND owner_id=? ORDER BY node_id LIMIT 201", (prompt_id, owner_id)).fetchall()
        if len(rows) > 200:
            raise SourceError("cloud_evidence_limit")
        return [cloud_evidence(dict(row)) for row in rows]
