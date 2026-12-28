"""Ledger for paid cloud calls whose waiting must not occupy a worker.

A video generation holds its ComfyUI worker for minutes while the provider is
busy. The point of this ledger is to let the worker go as soon as the provider
has accepted the task, without ever paying twice for the same logical call.

The rule the whole design rests on: write the submission intent to disk before
the POST, and record the provider id as soon as the response arrives. If the
process dies in between, the call is *unknown*, not *retryable*. Reclaiming an
expired lease is allowed to resume polling and downloading; it is never allowed
to send another paid request on its own.
"""

import json
import os
import sqlite3
import time
import uuid
from contextlib import closing
from typing import Optional

STAGED = "staged"
READY = "ready"
SUBMITTING = "submitting"
POLLING = "polling"
RECEIVING = "receiving"
SUCCEEDED = "succeeded"
FAILED = "failed"
SUBMISSION_UNKNOWN = "submission_unknown"
CANCEL_REQUESTED = "cancel_requested"
CANCELLED = "cancelled"

TERMINAL_STATES = (SUCCEEDED, FAILED, CANCELLED)
# States a waiting prompt no longer has to wait for. An unknown submission is
# not terminal for the ledger (it stays open for reconciliation), but nothing
# will move it automatically, so the prompt must wake up and surface it.
SETTLED_STATES = TERMINAL_STATES + (SUBMISSION_UNKNOWN,)

# Where a submission stood when it was interrupted. Only PREPARING proves the
# paid request never left this machine.
PHASE_PREPARING = "preparing"
PHASE_POSTING = "posting"
PHASE_POSTED = "posted"
SUBMITTED_STATES = (POLLING, RECEIVING, SUCCEEDED, FAILED, CANCEL_REQUESTED, CANCELLED)


class CloudCallConflict(RuntimeError):
    """The same logical call was staged with a different request fingerprint."""


class StaleLease(ValueError):
    """The writer's lease was taken over; its late write was refused.

    A ValueError so existing "the call moved on" handlers keep working.
    """


def _lease_clause(lease):
    """SQL guard that a write still comes from the current lease holder.

    ``lease`` is ``(lease_owner, generation)`` as returned when the lease was
    taken; None keeps the older state-only guard for callers that own the call
    by other means (a failing prompt, an operator).
    """
    if lease is None:
        return "", ()
    owner, generation = lease
    return " AND lease_owner = ? AND generation = ?", (str(owner), int(generation))


def _provider_clause(providers):
    """SQL filter on the provider column; None means every provider."""
    if providers is None:
        return "", ()
    names = tuple(str(name) for name in providers)
    if not names:
        return " AND 0", ()
    return " AND provider IN (" + ", ".join("?" for _ in names) + ")", names


class CloudCallStore:
    """Durable state of every paid call, keyed by its position in the graph."""

    # Exposed so callers can catch it without importing this module by name.
    StaleLease = StaleLease

    def __init__(self, database: str, busy_timeout_ms: int = 15000, lease_seconds: int = 1800):
        self.database = os.fspath(database)
        self.busy_timeout_ms = max(1000, int(busy_timeout_ms))
        self.lease_seconds = max(30, int(lease_seconds))
        self.active_claim = None
        os.makedirs(os.path.dirname(os.path.abspath(self.database)), exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        factory = sqlite3.Connection
        if __package__ and os.getenv("AM_SQLITE_METRICS", "1") == "1":
            from .sqlite_metrics import TimedConnection
            factory = TimedConnection
        connection = sqlite3.connect(
            self.database,
            timeout=self.busy_timeout_ms / 1000,
            factory=factory, isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS scheduler_cloud_calls (
                    call_id TEXT PRIMARY KEY,
                    prompt_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    list_index INTEGER NOT NULL,
                    operation_index INTEGER NOT NULL,
                    provider TEXT NOT NULL,
                    adapter_version TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    input_refs TEXT,
                    state TEXT NOT NULL,
                    provider_state TEXT,
                    provider_task_id TEXT,
                    result_refs TEXT,
                    error TEXT,
                    reconcile_reason TEXT,
                    lease_owner TEXT,
                    lease_expires_at REAL,
                    generation INTEGER NOT NULL DEFAULT 0,
                    next_poll_at REAL,
                    poll_attempts INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE (prompt_id, node_id, list_index, operation_index)
                );
                CREATE TABLE IF NOT EXISTS scheduler_video_receipts (call_id TEXT PRIMARY KEY);
                CREATE INDEX IF NOT EXISTS scheduler_cloud_calls_state
                    ON scheduler_cloud_calls(state, next_poll_at);
                CREATE INDEX IF NOT EXISTS scheduler_cloud_calls_owner
                    ON scheduler_cloud_calls(owner_id, state);
                """
            )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(scheduler_cloud_calls)")}
            if "submit_phase" not in columns:
                try:
                    connection.execute("ALTER TABLE scheduler_cloud_calls ADD COLUMN submit_phase TEXT")
                except sqlite3.OperationalError as error:
                    # Another instance migrated first.
                    if "duplicate column" not in str(error).lower():
                        raise

    # -- staging ---------------------------------------------------------

    def stage(
        self,
        prompt_id: str,
        owner_id: str,
        node_id: str,
        list_index: int,
        operation_index: int,
        provider: str,
        adapter_version: str,
        request_fingerprint: str,
        input_refs: Optional[dict] = None,
    ) -> dict:
        """Record a call before anything is sent, returning the existing row if known.

        Re-staging the same position is normal (a retried prompt, a resume).
        Re-staging it with a different fingerprint means the inputs changed
        underneath a paid call, which must stop and be looked at rather than
        silently submitted again.
        """
        now = time.time()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    """
                    SELECT * FROM scheduler_cloud_calls
                    WHERE prompt_id = ? AND node_id = ? AND list_index = ? AND operation_index = ?
                    """,
                    (prompt_id, node_id, int(list_index), int(operation_index)),
                ).fetchone()
                if existing:
                    if existing["owner_id"] != (owner_id or "") or existing["provider"] != provider:
                        raise CloudCallConflict("Call owner or provider does not match")
                    if existing["request_fingerprint"] != request_fingerprint:
                        connection.execute("ROLLBACK")
                        raise CloudCallConflict(
                            "同一调用位置出现了不同的输入指纹，已停止自动提交"
                        )
                    connection.execute("COMMIT")
                    return dict(existing)
                call_id = uuid.uuid4().hex
                connection.execute(
                    """
                    INSERT INTO scheduler_cloud_calls (
                        call_id, prompt_id, owner_id, node_id, list_index, operation_index,
                        provider, adapter_version, request_fingerprint, input_refs,
                        state, generation, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        call_id,
                        prompt_id,
                        owner_id or "",
                        str(node_id),
                        int(list_index),
                        int(operation_index),
                        str(provider),
                        str(adapter_version),
                        str(request_fingerprint),
                        json.dumps(input_refs or {}, ensure_ascii=False),
                        STAGED,
                        now,
                        now,
                    ),
                )
                connection.execute("COMMIT")
                return self.get(call_id)
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def get(self, call_id: str) -> Optional[dict]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_cloud_calls WHERE call_id = ?", (call_id,)
            ).fetchone()
        return dict(row) if row else None

    def find(self, prompt_id: str, node_id: str, list_index: int, operation_index: int) -> Optional[dict]:
        """The call at one exact position: prompt, node, list item, operation."""
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT * FROM scheduler_cloud_calls
                WHERE prompt_id = ? AND node_id = ? AND list_index = ? AND operation_index = ?
                """,
                (prompt_id, str(node_id), int(list_index), int(operation_index)),
            ).fetchone()
        return dict(row) if row else None

    def by_prompt(self, prompt_id: str) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM scheduler_cloud_calls WHERE prompt_id = ? "
                "ORDER BY node_id, list_index, operation_index",
                (prompt_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # -- submission ------------------------------------------------------

    def _authorize_send(self, db, call_id):
        if self.active_claim is None:
            return
        claim = self.active_claim()
        if not claim or not db.execute("""
            SELECT 1 FROM scheduler_cloud_calls c
            JOIN scheduler_jobs j ON j.prompt_id=c.prompt_id AND j.owner_id=c.owner_id
            JOIN scheduler_workers w ON w.port=j.worker_port AND w.active_prompt_id=j.prompt_id
                AND w.claim_id=j.claim_id AND w.worker_epoch IS j.worker_epoch
            WHERE c.call_id=? AND j.prompt_id=? AND j.claim_id=? AND j.status='running'
              AND w.quarantine_reason IS NULL
        """, (call_id, *claim)).fetchone():
            raise StaleLease("Queue claim no longer authorizes a paid request")

    def begin_submission(self, call_id: str, lease_owner: str) -> dict:
        """Write the intent to POST, bump the generation, and take the lease.

        Must complete before the request leaves the machine. A call that is
        already in an unknown or submitted state refuses to start over.
        """
        now = time.time()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT state FROM scheduler_cloud_calls WHERE call_id = ?", (call_id,)
                ).fetchone()
                if not row:
                    raise KeyError(f"unknown cloud call {call_id}")
                self._authorize_send(connection, call_id)
                if row["state"] != STAGED:
                    raise ValueError(
                        f"调用已进入 {row['state']}，不允许重新提交付费请求"
                    )
                connection.execute(
                    """
                    UPDATE scheduler_cloud_calls
                    SET state = ?, submit_phase = ?, lease_owner = ?, lease_expires_at = ?,
                        generation = generation + 1, error = NULL, updated_at = ?
                    WHERE call_id = ?
                    """,
                    (SUBMITTING, PHASE_PREPARING, str(lease_owner), now + self.lease_seconds, now, call_id),
                )
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return self.get(call_id)

    def mark_posting(self, call_id: str, lease_owner: str, generation: Optional[int] = None) -> dict:
        """Record that the paid request is about to leave, renewing the lease.

        From here on an interruption can no longer be proven harmless: the
        provider may have accepted the task even if no response came back.
        """
        now = time.time()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._authorize_send(connection, call_id)
                now = time.time()
                guard = "" if generation is None else " AND generation = ?"
                params = () if generation is None else (int(generation),)
                changed = connection.execute(
                    """
                    UPDATE scheduler_cloud_calls
                    SET submit_phase = ?, lease_expires_at = ?, updated_at = ?
                    WHERE call_id = ? AND state = ? AND lease_owner = ?
                      AND submit_phase = ? AND lease_expires_at > ?
                    """ + guard,
                    (PHASE_POSTING, now + self.lease_seconds, now, call_id, SUBMITTING,
                     str(lease_owner), PHASE_PREPARING, now)
                    + params,
                ).rowcount
                if not changed:
                    connection.execute("ROLLBACK")
                    raise StaleLease("调用已不由本进程提交，停止发送付费请求")
                if getattr(self, 'security', None):
                    call = connection.execute('SELECT * FROM scheduler_cloud_calls WHERE call_id=?', (call_id,)).fetchone()
                    self.security.reserve(call)
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return self.get(call_id)

    def reconcile_interrupted(self, now: Optional[float] = None, providers=None) -> list[dict]:
        """Settle submissions whose submitting process vanished.

        A row stuck in ``submitting`` with an expired lease belongs to a process
        that died mid-submission. If it never reached the POST, the call failed
        cleanly; otherwise the provider may have the task, so it becomes
        ``submission_unknown`` and is never resent automatically. Rows written
        before phases were recorded count as posted, which is the safe side.
        """
        now = time.time() if now is None else now
        settled = []
        where, extra = _provider_clause(providers)
        with closing(self._connect()) as connection:
            # Idle ledgers never enter the writer queue. Re-read under lock below.
            if not connection.execute(
                "SELECT 1 FROM scheduler_cloud_calls WHERE state=? AND lease_expires_at<=?" + where + " LIMIT 1",
                (SUBMITTING, now) + extra,
            ).fetchone():
                return []
            connection.execute("BEGIN IMMEDIATE")
            try:
                rows = connection.execute(
                    """
                    SELECT call_id, submit_phase FROM scheduler_cloud_calls
                    WHERE state = ? AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
                    """ + where,
                    (SUBMITTING, now) + extra,
                ).fetchall()
                for row in rows:
                    if row["submit_phase"] == PHASE_PREPARING:
                        connection.execute(
                            """
                            UPDATE scheduler_cloud_calls
                            SET state = ?, error = ?, lease_owner = NULL, lease_expires_at = NULL,
                                next_poll_at = NULL, updated_at = ?
                            WHERE call_id = ? AND state = ?
                            """,
                            (FAILED, "提交进程在发送付费请求前中断，未向供应商提交", now,
                             row["call_id"], SUBMITTING),
                        )
                    else:
                        connection.execute(
                            """
                            UPDATE scheduler_cloud_calls
                            SET state = ?, reconcile_reason = ?, lease_owner = NULL,
                                lease_expires_at = NULL, updated_at = ?
                            WHERE call_id = ? AND state = ?
                            """,
                            (SUBMISSION_UNKNOWN,
                             "提交进程在付费请求发出后、任务号落库前中断，结果未知，需人工核对",
                             now, row["call_id"], SUBMITTING),
                        )
                    settled.append(row["call_id"])
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return [self.get(call_id) for call_id in settled]

    def record_media(self, call_id: str, object_keys: list) -> dict:
        """Remember the uploaded reference objects so the collect step can delete them.

        Nothing may be deleted before the provider has finished: it fetches the
        signed URLs after the worker was released.
        """
        now = time.time()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT input_refs FROM scheduler_cloud_calls WHERE call_id = ?", (call_id,)
                ).fetchone()
                if not row:
                    raise KeyError(call_id)
                refs = json.loads(row["input_refs"] or "{}")
                refs["oss_keys"] = list(object_keys or [])
                connection.execute(
                    "UPDATE scheduler_cloud_calls SET input_refs = ?, updated_at = ? WHERE call_id = ?",
                    (json.dumps(refs, ensure_ascii=False), now, call_id),
                )
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return self.get(call_id)

    def record_submitted(self, call_id: str, provider_task_id: str, lease=None, request_id="") -> dict:
        """Record the provider's task id; refuses a writer whose lease was taken.

        A refused late write still leaves the task id on the row as
        reconciliation evidence, without changing its state: the provider did
        accept a task, and whoever settles the row by hand needs that id.
        """
        now = time.time()
        guard, params = _lease_clause(lease)
        task_id = str(provider_task_id)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                changed = connection.execute(
                    """
                    UPDATE scheduler_cloud_calls
                    SET state = ?, provider_task_id = ?, next_poll_at = ?, submit_phase = ?,
                        input_refs = CASE WHEN ? = '' THEN input_refs
                            ELSE json_set(COALESCE(input_refs, '{}'), '$.request_id', ?) END,
                        lease_owner = NULL, lease_expires_at = NULL, updated_at = ?
                    WHERE call_id = ? AND state = ?
                    """ + guard,
                    (POLLING, task_id, now, PHASE_POSTED, request_id, request_id, now, call_id, SUBMITTING) + params,
                ).rowcount
                if not changed:
                    connection.execute(
                        """
                        UPDATE scheduler_cloud_calls
                        SET provider_task_id = ?,
                            reconcile_reason = COALESCE(reconcile_reason || '；', '') || ?,
                            updated_at = ?
                        WHERE call_id = ? AND provider_task_id IS NULL
                        """,
                        (task_id, f"迟到的提交结果返回了任务号 {task_id}，未自动接管", now, call_id),
                    )
                    connection.execute("COMMIT")
                    raise StaleLease("调用已被接管或不在提交中，任务号仅作为对账证据保留")
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return self.get(call_id)

    def record_submission_unknown(self, call_id: str, reason: str, lease=None) -> dict:
        """The request may have reached the provider but no id came back."""
        now = time.time()
        guard, params = _lease_clause(lease)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                changed = connection.execute(
                    """
                    UPDATE scheduler_cloud_calls
                    SET state = ?, reconcile_reason = ?, lease_owner = NULL,
                        lease_expires_at = NULL, updated_at = ?
                    WHERE call_id = ? AND state IN (?, ?)
                    """ + guard,
                    (SUBMISSION_UNKNOWN, reason or "提交结果未知", now, call_id, SUBMITTING, STAGED) + params,
                ).rowcount
                if not changed:
                    connection.execute("ROLLBACK")
                    raise StaleLease("调用不在可标记为待核对的状态")
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return self.get(call_id)

    # -- waiting ---------------------------------------------------------

    def pollable(self, now: Optional[float] = None, limit: int = 100, providers=None) -> list[dict]:
        """Calls whose next poll is due and whose lease is free or expired.

        ``providers`` limits the rows to those one adapter can query. The
        filter runs before LIMIT, so a backlog at one provider never fills the
        batch of another provider's poller.
        """
        now = time.time() if now is None else now
        where, extra = _provider_clause(providers)
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT * FROM scheduler_cloud_calls
                WHERE state IN (?, ?)
                  AND (next_poll_at IS NULL OR next_poll_at <= ?)
                  AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
                """ + where + """
                ORDER BY next_poll_at ASC
                LIMIT ?
                """,
                (POLLING, RECEIVING, now, now) + extra + (int(limit),),
            ).fetchall()
        return [dict(row) for row in rows]

    def take_lease(self, call_id: str, lease_owner: str, state: str) -> Optional[dict]:
        """Take over polling or receiving; refuses to touch submitted-unknown rows."""
        now = time.time()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                changed = connection.execute(
                    """
                    UPDATE scheduler_cloud_calls
                    SET lease_owner = ?, lease_expires_at = ?, state = ?, updated_at = ?,
                        generation = generation + 1
                    WHERE call_id = ?
                      AND state IN (?, ?, ?)
                      AND (lease_expires_at IS NULL OR lease_expires_at <= ?)
                    """,
                    (
                        str(lease_owner),
                        now + self.lease_seconds,
                        state,
                        now,
                        call_id,
                        POLLING,
                        RECEIVING,
                        state,
                        now,
                    ),
                ).rowcount
                if not changed:
                    connection.execute("ROLLBACK")
                    return None
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return self.get(call_id)

    def record_poll(
        self,
        call_id: str,
        next_poll_at: float,
        provider_state: str = "",
        error: str = "",
        lease=None,
    ) -> dict:
        now = time.time()
        guard, params = _lease_clause(lease)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                changed = connection.execute(
                    """
                    UPDATE scheduler_cloud_calls
                    SET next_poll_at = ?, poll_attempts = poll_attempts + 1,
                        provider_state = CASE WHEN ? = '' THEN provider_state ELSE ? END,
                        error = CASE WHEN ? = '' THEN NULL ELSE ? END,
                        lease_owner = NULL, lease_expires_at = NULL,
                        updated_at = ?
                    WHERE call_id = ? AND state IN (?, ?)
                    """ + guard,
                    (
                        float(next_poll_at),
                        provider_state,
                        provider_state,
                        error,
                        error,
                        now,
                        call_id,
                        POLLING,
                        RECEIVING,
                    ) + params,
                ).rowcount
                if lease is not None and not changed:
                    connection.execute("ROLLBACK")
                    raise StaleLease("查询租约已被接管，丢弃迟到的查询结果")
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return self.get(call_id)

    # -- completion ------------------------------------------------------

    def finish(
        self,
        call_id: str,
        succeeded: bool,
        result_refs: Optional[dict] = None,
        error: str = "",
        lease=None,
        provider_state: Optional[str] = None,
    ) -> dict:
        now = time.time()
        guard, params = _lease_clause(lease)
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                changed = connection.execute(
                    """
                    UPDATE scheduler_cloud_calls
                    SET state = ?, result_refs = ?, error = ?, lease_owner = NULL,
                        provider_state = COALESCE(?, provider_state),
                        lease_expires_at = NULL, next_poll_at = NULL, updated_at = ?
                    WHERE call_id = ? AND state IN (?, ?, ?, ?, ?)
                    """ + guard,
                    (
                        SUCCEEDED if succeeded else FAILED,
                        json.dumps(result_refs or {}, ensure_ascii=False) if succeeded else None,
                        error or None,
                        provider_state or None,
                        now,
                        call_id,
                        POLLING,
                        RECEIVING,
                        SUBMITTING,
                        SUBMISSION_UNKNOWN,
                        STAGED,
                    ) + params,
                ).rowcount
                if not changed:
                    connection.execute("ROLLBACK")
                    if lease is not None:
                        raise StaleLease("租约已被接管或调用已结束，拒绝迟到的结果写回")
                    raise ValueError("调用已是终态，不能再次结束")
                if succeeded and (result_refs or {}).get("video_url"):
                    connection.execute("INSERT OR IGNORE INTO scheduler_video_receipts VALUES (?)", (call_id,))
                connection.execute("COMMIT")
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        if getattr(self, 'security', None):
            try:
                self.security.settled(call_id)
            except (OSError, sqlite3.Error):
                # Keep the reservation conservative, never retry a completed provider call.
                import logging
                logging.getLogger(__name__).error('Security reconciliation required for %s', call_id)
        return self.get(call_id)

    def update_video_delivery(self, call, **changes):
        """Compare-and-swap delivery metadata without reopening a settled paid call."""
        if not changes.keys() <= {"video_url", "original_url_hash", "download_retry_at"}:
            raise ValueError("Invalid delivery fields")
        refs = json.loads(call["result_refs"])
        refs.update(changes)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            self._authorize_send(db, call["call_id"])
            changed = db.execute("""
                UPDATE scheduler_cloud_calls SET result_refs=?
                WHERE call_id=? AND owner_id=? AND prompt_id=? AND state='succeeded' AND result_refs=?
            """, (json.dumps(refs, ensure_ascii=False), call["call_id"], call["owner_id"],
                  call["prompt_id"], call["result_refs"])).rowcount
            db.commit()
            return bool(changed)

    def needs_reconcile(self) -> list[dict]:
        """Calls that must be checked by hand before anything else happens."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM scheduler_cloud_calls WHERE state = ? ORDER BY created_at",
                (SUBMISSION_UNKNOWN,),
            ).fetchall()
        return [dict(row) for row in rows]

    def prompts_ready_to_resume(self) -> list[str]:
        """Prompts whose every call has settled, so their workflow may wake up.

        A prompt stays suspended while any of its calls is still being waited on.
        This query is the single source for that decision, so a resumed prompt
        and the poller can never disagree about whether it is finished.
        """
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT prompt_id
                FROM scheduler_cloud_calls
                GROUP BY prompt_id
                HAVING SUM(CASE WHEN state IN (?, ?, ?, ?) THEN 0 ELSE 1 END) = 0
                """,
                SETTLED_STATES,
            ).fetchall()
        return [row["prompt_id"] for row in rows]

    def unresolved_prompt_ids(self) -> list[str]:
        """Prompts that still have at least one call in flight."""
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT prompt_id
                FROM scheduler_cloud_calls
                WHERE state NOT IN (?, ?, ?)
                """,
                TERMINAL_STATES,
            ).fetchall()
        return [row["prompt_id"] for row in rows]
