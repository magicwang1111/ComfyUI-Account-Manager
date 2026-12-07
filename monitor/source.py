"""Read-only, bounded projections of the existing shared scheduler database."""

import hashlib
import math
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .diagnostics import MAX_ERROR, STATES, TERMINAL, cloud_evidence

REQUIRED = ("sequence", "prompt_id", "owner_id", "status", "submitted_at")
OPTIONAL = ("ingress_port", "worker_port", "started_at", "finished_at", "wait_round", "heartbeat_at")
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
    def __init__(self, path):
        self.path = Path(path).resolve()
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
            parts += [f"substr(error,1,{MAX_ERROR + 1}) AS diagnostic_error" if "error" in columns else "NULL AS diagnostic_error"]
        return ",".join(parts)

    def rows(self, db, where, params=(), order="sequence ASC", limit=200):
        # where/order are constructed only by internal sync code, never HTTP input.
        sql = f"SELECT {self.projection(db, errors=True)} FROM scheduler_jobs WHERE {where} ORDER BY {order} LIMIT ?"
        return [safe_job_times(dict(row)) for row in db.execute(sql, (*params, int(limit)))]

    def by_ids(self, db, ids):
        if not ids:
            return []
        return self.rows(db, "prompt_id IN (" + ",".join("?" for _ in ids) + ")", tuple(ids), limit=len(ids))

    def snapshot(self):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            projection = self.projection(db)
            columns = self.columns(db, "scheduler_workers")
            required = {"port", "pid", "active_prompt_id", "last_heartbeat"}
            if required - columns:
                raise SourceError("missing_columns:" + ",".join(sorted(required - columns)))
            workers = [dict(row) for row in db.execute("SELECT port,pid,active_prompt_id,last_heartbeat FROM scheduler_workers")]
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
