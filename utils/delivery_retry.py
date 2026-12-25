"""Retry delivering a paid result without generating it again.

The provider finishing and the file landing on this server are separate
steps. When a prompt fails at the download step after every paid call
succeeded, the video exists at the provider and its URL is in the cloud call
ledger, but the user sees a failed task, and running it again would pay again.

This records such failures and lets the owner (or an admin) put the same
prompt back in the queue. Reusing the prompt id is what makes it safe: the
checkpoint restores every node that already finished, the Wan node answers
from the ledger instead of submitting, and only the download runs again.

A retry is refused when it could not be that cheap: a paid call is not
succeeded, the checkpoint is gone, or the window ran out (the provider URL
expires about 26 hours after generation and failed checkpoints are kept 24).
"""

import asyncio
import hashlib
import json
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

# Nodes whose failure means "the result exists but was not delivered".
DOWNLOAD_NODE_CLASSES = (
    "Wan 3.0 API Preview Video",
    "ComfyUI-Seedance Preview Video",
    # Local concatenation after every paid clip was delivered.
    "ComfyUI-LLM Concat Video Files",
)

# Stay inside the 24 h failed-checkpoint retention and the URL lifetime.
RETRY_WINDOW_SECONDS = 20 * 3600

RETRYABLE = "retryable"
REQUEUED = "requeued"
DELIVERED = "delivered"
EXPIRED = "expired"


class DirectRefused(Exception):
    pass


class RetryRefused(Exception):
    """The prompt cannot be retried; the message says why, for the user."""


def _url_expiry(url):
    """Epoch seconds from a signed URL's Expires parameter, if it has one."""
    try:
        values = parse_qs(urlsplit(str(url)).query)
    except ValueError:
        return None
    for key in ("Expires", "expires", "X-Expires"):
        if key in values:
            try:
                return float(values[key][0])
            except (TypeError, ValueError):
                return None
    return None


class DeliveryRetry:
    def __init__(self, scheduler, ledger, checkpoint_root, window=RETRY_WINDOW_SECONDS,
                 download_classes=DOWNLOAD_NODE_CLASSES):
        self.scheduler = scheduler
        self.ledger = ledger
        self.checkpoint_root = Path(checkpoint_root)
        self.window = float(window)
        self.download_classes = tuple(download_classes)
        with closing(scheduler._connect()) as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduler_delivery_retries (
                    prompt_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    node_id TEXT,
                    node_type TEXT,
                    error TEXT,
                    state TEXT NOT NULL,
                    retries INTEGER NOT NULL DEFAULT 0,
                    failed_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )

    # -- recording -----------------------------------------------------------

    def record_failure(self, prompt_id, messages):
        """Called when a prompt failed. Returns the row if it is retryable."""
        error = None
        for event, data in messages or ():
            if event == "execution_error" and isinstance(data, dict):
                error = data
        if not error or str(error.get("node_type") or "") not in self.download_classes:
            return None
        calls = self.ledger.by_prompt(prompt_id)
        if not calls or any(call["state"] != "succeeded" for call in calls):
            return None
        job = self.scheduler.get_job(prompt_id)
        if not job:
            return None
        now = time.time()
        expires = now + self.window
        for call in calls:
            try:
                refs = json.loads(call.get("result_refs") or "{}")
            except (TypeError, ValueError):
                refs = {}
            url_expiry = _url_expiry(refs.get("video_url"))
            if url_expiry:
                expires = min(expires, url_expiry - 600)
            expires = min(expires, float(call["updated_at"]) + self.window)
        message = str(error.get("exception_message") or "")[:2000]
        with closing(self.scheduler._connect()) as db:
            db.execute(
                """
                INSERT INTO scheduler_delivery_retries
                    (prompt_id, owner_id, node_id, node_type, error, state, failed_at, expires_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(prompt_id) DO UPDATE SET
                    node_id=excluded.node_id, node_type=excluded.node_type, error=excluded.error,
                    state=excluded.state, failed_at=excluded.failed_at,
                    expires_at=MIN(scheduler_delivery_retries.expires_at, excluded.expires_at),
                    updated_at=excluded.updated_at
                """,
                (prompt_id, job["owner_id"] or "", str(error.get("node_id") or ""),
                 str(error.get("node_type") or ""), message, RETRYABLE, now, expires, now),
            )
        return self.get(prompt_id)

    def record_success(self, prompt_id):
        with closing(self.scheduler._connect()) as db:
            db.execute(
                "UPDATE scheduler_delivery_retries SET state=?, updated_at=? WHERE prompt_id=? AND state=?",
                (DELIVERED, time.time(), prompt_id, REQUEUED),
            )

    # -- reading -------------------------------------------------------------

    def get(self, prompt_id):
        with closing(self.scheduler._connect()) as db:
            row = db.execute("SELECT * FROM scheduler_delivery_retries WHERE prompt_id=?", (prompt_id,)).fetchone()
        return dict(row) if row else None

    def retryable(self, prompt_ids):
        """{prompt_id: {"expires_at": ...}} for those the owner can retry now."""
        ids = [str(p) for p in prompt_ids if p]
        if not ids:
            return {}
        now = time.time()
        with closing(self.scheduler._connect()) as db:
            rows = db.execute(
                "SELECT prompt_id, expires_at, retries FROM scheduler_delivery_retries "
                f"WHERE state=? AND expires_at>? AND prompt_id IN ({','.join('?' * len(ids))})",
                (RETRYABLE, now, *ids),
            ).fetchall()
        return {row["prompt_id"]: {"expires_at": row["expires_at"], "retries": row["retries"]} for row in rows}

    # -- retrying ------------------------------------------------------------

    def _manifest(self, prompt_id):
        return self.checkpoint_root / hashlib.sha256(prompt_id.encode()).hexdigest() / "manifest.json"

    def retry(self, prompt_id, user_id, admin=False, direct=None, source=None):
        """Put the failed prompt back in the queue under the same id."""
        now = time.time()
        with closing(self.scheduler._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT * FROM scheduler_delivery_retries WHERE prompt_id=?",
                                 (prompt_id,)).fetchone()
                if not row or (row["owner_id"] != user_id and not admin):
                    raise KeyError(prompt_id)
                if row["state"] != RETRYABLE:
                    raise RetryRefused("该任务当前不能重新下载。")
                if now >= row["expires_at"]:
                    db.execute("UPDATE scheduler_delivery_retries SET state=?, updated_at=? WHERE prompt_id=?",
                               (EXPIRED, now, prompt_id))
                    db.execute("COMMIT")
                    raise RetryRefused("视频链接或检查点已超过保留期，无法自动重新下载；请联系管理员按任务号核对。")
                job = db.execute("SELECT status FROM scheduler_jobs WHERE prompt_id=?", (prompt_id,)).fetchone()
                if not job or job["status"] != "failed":
                    raise RetryRefused("任务已不是失败状态。")
                states = [r[0] for r in db.execute(
                    "SELECT state FROM scheduler_cloud_calls WHERE prompt_id=?", (prompt_id,))]
                if not states or any(state != "succeeded" for state in states):
                    raise RetryRefused("该任务的云端调用并非全部成功，重新运行可能再次付费，已拒绝。")
                if not self._manifest(prompt_id).is_file():
                    raise RetryRefused("任务检查点已回收，重新运行会重复执行上游节点，已拒绝。")
                db.execute('DELETE FROM scheduler_direct WHERE prompt_id=?', (prompt_id,))
                if direct:
                    entries = db.execute("SELECT owner_id,status FROM scheduler_jobs JOIN scheduler_direct USING(prompt_id) "
                                         "WHERE status IN ('running','queued')").fetchall()
                    for state, limit, code in [('queued', direct['waiting'], 'queue_full'),
                                               ('running', direct['tasks'], 'concurrency_exceeded')]:
                        users = [uid for uid, status in entries if status == state]
                        if users.count(user_id) >= direct.get('user_waiting' if state == 'queued' else 'user_tasks', 1):
                            raise DirectRefused('api_user_'+code)
                        if len(users) >= limit:
                            raise DirectRefused('api_global_'+code)
                    budget = self.scheduler.disk_budget
                    if budget and not budget.reserve(db, prompt_id, budget.delivery_bytes):
                        raise DirectRefused('api_disk_reservation_failed')
                    db.execute('INSERT INTO scheduler_direct VALUES(?)', (prompt_id,))
                db.execute(
                    "UPDATE scheduler_jobs SET status='queued', worker_port=NULL, started_at=NULL, "
                    "finished_at=NULL, heartbeat_at=NULL, error=NULL, disk_wait=NULL, retry_source=? "
                    "WHERE prompt_id=? AND status='failed'",
                    (source or ('api' if direct else 'unknown'), prompt_id),
                )
                db.execute(
                    "UPDATE scheduler_delivery_retries SET state=?, retries=retries+1, updated_at=? WHERE prompt_id=?",
                    (REQUEUED, now, prompt_id),
                )
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        return self.get(prompt_id)


def make_retry_handler(retry, is_admin, notify=None):
    """aiohttp handler for POST /account_manager/delivery-retry/{prompt_id}.

    ``request["user_id"]`` is set by the JWT middleware. Only the owner or an
    admin may retry; anyone else gets 404, as if the task did not exist.
    """
    from aiohttp import web

    async def retry_delivery(request):
        user_id = request.get("user_id")
        if not user_id:
            raise web.HTTPUnauthorized()
        try:
            row = await asyncio.to_thread(retry.retry, request.match_info["prompt_id"], user_id,
                                          admin=bool(is_admin(user_id)), direct=request.get('am_direct'),
                                          source=request.get('am_source'))
        except DirectRefused as error:
            from .direct_http import reject
            return reject(str(error), 60)
        except KeyError:
            raise web.HTTPNotFound()
        except RetryRefused as error:
            return web.json_response({"error": str(error)}, status=409)
        if notify is not None:
            notify()
        return web.json_response({"prompt_id": row["prompt_id"], "state": row["state"], "retries": row["retries"]})

    return retry_delivery
