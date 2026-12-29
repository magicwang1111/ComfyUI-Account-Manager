"""Monitor-owned task index and restartable, bounded source synchronization."""

import json
import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .diagnostics import ACTIVE, REASONS, classify_error, diagnose
from .source import SourceError, safe_job_times, safe_timestamp

LOG = logging.getLogger(__name__)

# Positive sequence numbers belong to scheduler_jobs, negative numbers to the
# historical archive. Sequence zero is reserved for direct Unix-socket jobs.
JOB_COLUMNS = (
    "request_source", "retry_source",
    "prompt_id", "sequence", "owner_id", "status", "ingress_port", "worker_port",
    "submitted_at", "started_at", "finished_at", "wait_round", "disk_wait",
    "reason_code", "summary", "response_model", "node_id", "node_type", "provider", "error_code",
    "suggestion", "diagnostic_source", "last_checked_at", "source_missing",
    "invalid_queue_time", "invalid_duration_time",
    "error_message", "message_state", "exception_type", "diagnostic_attempts", "diagnostic_checked_at",
)
DIAGNOSTIC_COLUMNS = ("reason_code", "summary", "response_model", "node_id", "node_type", "provider", "error_code",
                      "suggestion", "diagnostic_source", "error_message", "message_state", "exception_type")


def same_failure(old, row):
    return old and row["status"] == old["status"] == "failed" and all(
        row.get(key) == old.get(key) for key in ("owner_id", "finished_at", "wait_round"))


def monitor_connection(path):
    """Only the standalone monitor owns this database. Never use on source DBs."""
    db = sqlite3.connect(path, timeout=2)
    try:
        db.row_factory = sqlite3.Row
        if db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
            # Group syncs at checkpoints. Power loss can lose recent monitor
            # samples and cursors together, but the source is never modified.
            db.execute('PRAGMA synchronous=NORMAL')
            db.execute('PRAGMA wal_autocheckpoint=64')
        deadline = time.monotonic() + 8
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        return db
    except sqlite3.Error:
        db.close()
        raise


class Store:
    def __init__(self, path):
        self._keeper = None
        self.path = Path(path).resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if any(name.startswith("scheduler_") for name in tables) or "history" in tables:
                raise ValueError("Monitor target is an existing source database")
            if "monitor_meta" in tables:
                row = db.execute("SELECT value FROM monitor_meta WHERE key='schema_version'").fetchone()
                if row and row[0] != "1":
                    raise ValueError("Unsupported monitor schema version")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS monitor_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                INSERT OR IGNORE INTO monitor_meta VALUES('schema_version','1');
                CREATE TABLE IF NOT EXISTS sync_state(id INTEGER PRIMARY KEY CHECK(id=1),data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS jobs(
                    prompt_id TEXT PRIMARY KEY, sequence INTEGER NOT NULL, owner_id TEXT NOT NULL,
                    status TEXT NOT NULL, ingress_port INTEGER, worker_port INTEGER,
                    submitted_at REAL, started_at REAL, finished_at REAL, wait_round INTEGER NOT NULL DEFAULT 0,
                    disk_wait INTEGER NOT NULL DEFAULT 0, reason_code TEXT, summary TEXT,
                    node_id TEXT, node_type TEXT, provider TEXT, error_code TEXT, suggestion TEXT,
                    diagnostic_source TEXT, last_checked_at REAL NOT NULL, source_missing INTEGER NOT NULL DEFAULT 0,
                    invalid_queue_time INTEGER NOT NULL DEFAULT 0, invalid_duration_time INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS jobs_sequence ON jobs(sequence);
                CREATE INDEX IF NOT EXISTS jobs_submitted ON jobs(submitted_at DESC,prompt_id DESC);
                CREATE INDEX IF NOT EXISTS jobs_finished ON jobs(finished_at DESC,prompt_id DESC);
                CREATE INDEX IF NOT EXISTS jobs_owner_submitted ON jobs(owner_id,submitted_at DESC,prompt_id DESC);
                CREATE INDEX IF NOT EXISTS jobs_owner_finished ON jobs(owner_id,finished_at DESC,prompt_id DESC);
                CREATE INDEX IF NOT EXISTS jobs_status_checked ON jobs(status,last_checked_at,sequence);
                CREATE INDEX IF NOT EXISTS jobs_status_finished ON jobs(status,finished_at DESC,prompt_id DESC);
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            for column in ("invalid_queue_time", "invalid_duration_time"):
                if column not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            for column, kind in (("request_source", "TEXT"), ("retry_source", "TEXT"), ("response_model", "TEXT"), ("error_message", "TEXT"), ("message_state", "TEXT"),
                                 ("exception_type", "TEXT"), ("diagnostic_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                 ("diagnostic_checked_at", "REAL")):
                if column not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column} {kind}")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_diagnostic_backfill ON jobs(status,diagnostic_attempts,sequence DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_message_state ON jobs(status,message_state)")
            if "response_model" not in columns:
                db.execute("UPDATE jobs SET reason_code='response_truncated',summary=?,suggestion=? "
                           "WHERE status='failed' AND error_message LIKE '%peer closed connection without sending complete message body%'",
                           REASONS["response_truncated"])
            version = db.execute("SELECT value FROM monitor_meta WHERE key='error_record_version'").fetchone()
            if not version or version[0] != "2":
                db.execute("UPDATE jobs SET diagnostic_attempts=0,diagnostic_checked_at=NULL "
                           "WHERE status='failed' AND error_message IS NULL AND message_state IN ('missing','invalid','oversized')")
                db.execute("INSERT INTO monitor_meta VALUES('error_record_version','2') "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
            if db.execute("INSERT OR IGNORE INTO monitor_meta VALUES('provider_rejections_v1','1')").rowcount:
                # Only reclassify explicit evidence in previously sanitized monitor records.
                rows = db.execute("SELECT prompt_id,error_message,exception_type,error_code FROM jobs WHERE status='failed' "
                                  "AND reason_code IN ('unknown','cloud_failed','api_auth','service_error','api_rate_limit','gemini_no_image') "
                                  "AND error_message IS NOT NULL")
                updates = []
                for prompt_id, message, kind, code in rows:
                    reason, status = classify_error({"exception_message": message, "exception_type": kind, "status_code": code})
                    if reason in ("input_moderation", "output_moderation", "content_moderation", "identity_moderation",
                                  "ip_infringement", "account_restricted", "request_too_large", "api_quota"):
                        updates.append((reason, *REASONS[reason], status, prompt_id))
                db.executemany("UPDATE jobs SET reason_code=?,summary=?,suggestion=?,error_code=? WHERE prompt_id=?", updates)
            db.commit()

    def keep_open(self):
        # Owned by the single sync executor. No transaction or read snapshot
        # survives the call, so other connections can checkpoint normally.
        if self._keeper is None:
            db = self.connect()
            try:
                db.execute('SELECT 1 FROM monitor_meta LIMIT 1').fetchall()
            except sqlite3.Error:
                db.close()
                raise
            self._keeper = db

    def close(self):
        if self._keeper is not None:
            self._keeper.close()
            self._keeper = None

    def connect(self):
        return monitor_connection(self.path)

    @staticmethod
    def read_state(db):
        row = db.execute("SELECT data FROM sync_state WHERE id=1").fetchone()
        return json.loads(row[0]) if row else {}

    def sync_status(self):
        with closing(self.connect()) as db:
            state = self.read_state(db)
            count, first, last = db.execute("SELECT COUNT(*),MIN(submitted_at),MAX(submitted_at) FROM jobs").fetchone()
            archive = db.execute("SELECT value FROM monitor_meta WHERE key='legacy_total'").fetchone()
            historical = state.get('historical_total')
            if archive and historical is not None:
                historical += int(archive[0])
            error_counts = {row[0] or "unchecked": row[1] for row in db.execute(
                "SELECT message_state,COUNT(*) FROM jobs WHERE status='failed' GROUP BY message_state")}
        return {
            "imported": count, "historical_total": historical,
            "backfill_complete": bool(state.get("backfill_complete")),
            "last_success_at": state.get("last_success_at"), "error_code": state.get("error_code"),
            "coverage_from": safe_timestamp(first), "coverage_to": safe_timestamp(last),
            "increment_after": state.get("increment_after"),
            "last_full_reconcile_at": state.get("last_full_reconcile_at"),
            "database_bytes": self.path.stat().st_size,
            "partial": not state.get("backfill_complete", False) or bool(state.get("error_code")),
            "error_backfill": error_counts,
        }

    @staticmethod
    def put_state(db, state):
        db.execute("INSERT INTO sync_state VALUES(1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                   (json.dumps(state, separators=(",", ":")),))

    @staticmethod
    def upsert(db, rows, now):
        values, checks = [], []
        for raw in rows:
            raw = safe_job_times(raw)
            row = {key: raw.get(key) for key in JOB_COLUMNS}
            row["wait_round"] = max(0, int(raw.get("wait_round") or 0))
            row["disk_wait"] = int(bool(raw.get("disk_wait")))
            row.update(raw.get("diagnostic") or diagnose(raw["status"], raw.get("diagnostic_error"), row["wait_round"], context=raw))
            old = raw.get("cached")
            same = same_failure(old, row)
            attempted = raw.get("history_check", False) and row["status"] == "failed"
            row["diagnostic_attempts"] = ((old.get("diagnostic_attempts") or 0) if same else 0) + int(attempted and row["message_state"] != "unavailable")
            row["diagnostic_checked_at"] = now if attempted else old.get("diagnostic_checked_at") if same else None
            if same and not row["error_message"] and (old.get("error_message") or not attempted):
                row.update({key: old.get(key) for key in DIAGNOSTIC_COLUMNS})
            if row["status"] == "failed" and row["message_state"] == "missing" and row["diagnostic_attempts"] < 3:
                row["message_state"] = "pending"
            row.update(last_checked_at=now, source_missing=0)
            # Compare the final normalized diagnostics too. Only the active and
            # lost queues use last_checked_at to rotate their bounded batches.
            if old and all(row.get(k) == old[k] for k in JOB_COLUMNS if k != 'last_checked_at'):
                if row['status'] in ACTIVE or raw.get('lost_retry'):
                    checks.append((now, row['prompt_id']))
                continue
            values.append(tuple(row.get(key) for key in JOB_COLUMNS))
        if checks:
            db.executemany('UPDATE jobs SET last_checked_at=? WHERE prompt_id=?', checks)
        if not values:
            return
        names = ",".join(JOB_COLUMNS)
        setters = ",".join(f"{key}=excluded.{key}" for key in JOB_COLUMNS if key != "prompt_id")
        db.executemany(f"INSERT INTO jobs({names}) VALUES({','.join('?' for _ in JOB_COLUMNS)}) "
                       f"ON CONFLICT(prompt_id) DO UPDATE SET {setters}", values)


class SyncEngine:
    """One serialized caller; no transaction survives a tick.

    Runtime may retain a separate idle source handle to preserve WAL sidecars.
    """

    def __init__(self, source, store, batch_size=200, reconcile_seconds=60, *, tick_seconds=None):
        self.source, self.store = source, store
        self.batch_size = max(1, min(2000, int(batch_size)))
        self.reconcile_seconds = max(0, float(reconcile_seconds))
        self.tick_seconds = tick_seconds
        if source.path == store.path or (source.path.exists() and store.path.exists() and source.path.samefile(store.path)):
            raise ValueError("Source and monitor database must differ")

    def reconcile_limit(self, state, now):
        # Distribute one historical batch over normal ticks. Never catch up in
        # a burst after downtime or accelerate during rapid initial backfill.
        period = self.reconcile_seconds
        slices = max(1, int(period / self.tick_seconds)) if self.tick_seconds else 1
        elapsed = now - state.get('last_reconcile_at', 0)
        if 0 <= elapsed < period / slices:
            return 0
        phase = state.get('reconcile_phase', 0) % slices
        state['reconcile_phase'] = (phase + 1) % slices
        state['last_reconcile_at'] = now
        return (phase + 1) * self.batch_size // slices - phase * self.batch_size // slices

    def tick(self, now=None):
        now = time.time() if now is None else float(now)
        try:
            self._tick(now)
        except (OSError, sqlite3.DatabaseError, SourceError) as exc:
            # Only controlled codes are stored or returned; never SQLite paths/error text.
            if isinstance(exc, sqlite3.DatabaseError):
                LOG.warning('sync_database_error sqlite_code=%s', getattr(exc, 'sqlite_errorcode', None))
            if isinstance(exc, SourceError):
                code = str(exc) if str(exc).startswith("missing_columns:") else "source_changed"
            else:
                code = "source_unavailable" if isinstance(exc, OSError) else "database_unavailable"
            with closing(self.store.connect()) as db:
                state = self.store.read_state(db)
                state["error_code"] = code
                self.store.put_state(db, state)
                db.commit()
            return {"ok": False, "error_code": code}
        return {"ok": True, **self.store.sync_status()}

    def _tick(self, now):
        identity = self.source.identity()
        with closing(self.store.connect()) as local:
            state = self.store.read_state(local)
            # Rotate unresolved IDs even when they disappeared from the source's
            # active index. Disappearance is never interpreted as completion.
            unresolved = [row[0] for row in local.execute(
                "SELECT prompt_id FROM jobs WHERE sequence<>0 AND status IN ('queued','running','waiting') "
                "ORDER BY last_checked_at,sequence LIMIT ?", (self.batch_size,))]
            # Late results are most likely just after a worker disappears. Keep
            # periodic full reconciliation independent of this targeted retry.
            lost = [row[0] for row in local.execute("""
                SELECT prompt_id FROM jobs WHERE status='worker_lost' AND sequence>0
                AND (last_checked_at > :now OR :now - last_checked_at >= CASE
                    WHEN coalesce(finished_at, submitted_at, :now) > :now - 600 THEN 5
                    WHEN coalesce(finished_at, submitted_at, :now) > :now - 3600 THEN 30
                    WHEN coalesce(finished_at, submitted_at, :now) > :now - 86400 THEN 300
                    WHEN coalesce(finished_at, submitted_at, :now) > :now - 604800 THEN 1800
                    WHEN coalesce(finished_at, submitted_at, :now) > :now - 2592000 THEN 7200
                    ELSE 86400 END)
                ORDER BY last_checked_at,sequence LIMIT :batch
            """, {'now': now, 'batch': self.batch_size})]
            reconcile = self.reconcile_limit(state, now)
            old = []
            error_backfill = [dict(row) for row in local.execute(
                "SELECT * FROM jobs WHERE sequence<>0 AND status='failed' AND error_message IS NULL AND diagnostic_attempts<3 "
                "AND (diagnostic_checked_at IS NULL OR diagnostic_checked_at<=?) "
                "ORDER BY diagnostic_attempts,sequence DESC LIMIT ?", (now - 30, self.batch_size))]
            if reconcile:
                old = [dict(row) for row in local.execute(
                    "SELECT prompt_id,sequence FROM jobs WHERE sequence>? ORDER BY sequence LIMIT ?",
                    (state.get("reconcile_after", 0), reconcile))]

        with closing(self.source.connect()) as source:
            source.execute("BEGIN")
            self.source.projection(source)  # fail explicitly on incompatible schema
            maximum = source.execute("SELECT COALESCE(MAX(sequence),0) FROM scheduler_jobs").fetchone()[0]
            if state.get("identity") and (state["identity"] != identity or maximum < state.get("max_seen", 0)):
                raise SourceError("source_changed")
            if state.get("identity"):
                anchor = source.execute("SELECT prompt_id FROM scheduler_jobs WHERE sequence=?", (state.get("max_seen", 0),)).fetchone()
                if anchor and state.get("anchor_id") and anchor[0] != state["anchor_id"]:
                    raise SourceError("source_changed")
            else:
                state.update(identity=identity, high=maximum, increment_after=maximum,
                             backfill_before=maximum + 1, backfill_complete=maximum == 0,
                             historical_total=source.execute("SELECT COUNT(*) FROM scheduler_jobs").fetchone()[0])
            active = self.source.rows(source, "status IN ('queued','running','waiting') AND sequence>?",
                                      (state.get("active_after", 0),), limit=self.batch_size)
            state["active_after"] = active[-1]["sequence"] if len(active) == self.batch_size else 0
            new = self.source.rows(source, "sequence>?", (state["increment_after"],), limit=self.batch_size)
            if new:
                state["increment_after"] = new[-1]["sequence"]
            backfill = []
            if not state["backfill_complete"]:
                backfill = self.source.rows(source, "sequence<? AND sequence<=?",
                                           (state["backfill_before"], state["high"]), order="sequence DESC", limit=self.batch_size)
                if backfill:
                    state["backfill_before"] = backfill[-1]["sequence"]
                state["backfill_complete"] = len(backfill) < self.batch_size
            ids = list(dict.fromkeys(unresolved + lost + [row["prompt_id"] for row in old + error_backfill]))
            checked = []
            for offset in range(0, len(ids), self.batch_size):
                checked.extend(self.source.by_ids(source, ids[offset:offset + self.batch_size]))
            present = {row["prompt_id"] for row in checked}
            missing = set(ids) - present
            anchor = source.execute("SELECT prompt_id FROM scheduler_jobs WHERE sequence=?", (maximum,)).fetchone()
            state.update(max_seen=maximum, anchor_id=anchor[0] if anchor else None,
                         last_success_at=now, error_code=None)
            if reconcile:
                state["reconcile_after"] = old[-1]["sequence"] if len(old) == reconcile else 0
                if len(old) < reconcile:
                    state["last_full_reconcile_at"] = now
            source.execute("COMMIT")
        if self.source.identity() != identity:
            raise SourceError("source_changed")

        rows = {row["prompt_id"]: row for row in error_backfill + active + new + backfill + checked}
        with closing(self.store.connect()) as local:
            ids = list(rows)
            cached = {}
            for offset in range(0, len(ids), self.batch_size):
                batch = ids[offset:offset + self.batch_size]
                cached.update((r["prompt_id"], dict(r)) for r in local.execute(
                    "SELECT * FROM jobs WHERE prompt_id IN (" + ','.join('?' for _ in batch) + ')', batch))
            retries = set(lost)
            for row in rows.values():
                row['lost_retry'] = row['prompt_id'] in retries
                previous = cached.get(row["prompt_id"])
                row["cached"] = previous
                same = same_failure(previous, row)
                row["history_check"] = not same or (not previous.get("error_message") and
                    previous["diagnostic_attempts"] < 3 and (previous["diagnostic_checked_at"] is None or
                    previous["diagnostic_checked_at"] <= now - 30))
            values = list(rows.values())
            for offset in range(0, len(values), self.batch_size):
                self.source.diagnose_rows(values[offset:offset + self.batch_size])
            with local:
                self.store.upsert(local, values, now)
                local.executemany("UPDATE jobs SET source_missing=1,last_checked_at=? WHERE prompt_id=? "
                                  "AND (source_missing=0 OR ? OR status IN ('queued','running','waiting'))",
                                  [(now, prompt_id, prompt_id in retries) for prompt_id in missing])
                self.store.put_state(local, state)
