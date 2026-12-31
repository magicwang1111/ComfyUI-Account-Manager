import hashlib
import json
import logging
import math
import random
import uuid
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from typing import Callable, Optional

import psutil


QUEUED = "queued"
RUNNING = "running"
WAITING = "waiting"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"
WORKER_LOST = "worker_lost"
TERMINAL_STATES = (COMPLETED, FAILED, CANCELLED, WORKER_LOST)


def _beat_delay(port, interval, now):
    # Monotonic time is shared across processes on the deployment host. Each
    # worker owns one of eight slots. Late beats never cause a catch-up burst.
    phase = (int(port) - 8180) % 8 * interval / 8
    return (phase - now) % interval or interval


def _begin_heartbeat(connection):
    # Retry only acquisition. Never replay a transaction or extend the old 1s budget.
    deadline = time.monotonic() + 1.0
    for attempt in range(4):
        remaining = deadline - time.monotonic()
        timeout = max(0, int(remaining * 1000))
        connection.execute(f"PRAGMA busy_timeout={timeout if attempt == 3 else min(200, timeout)}")
        try:
            connection.execute("BEGIN IMMEDIATE")
            return attempt
        except sqlite3.OperationalError as error:
            remaining = deadline - time.monotonic()
            if attempt == 3 or remaining <= 0 or not is_sqlite_busy(error):
                raise
            time.sleep(min(remaining, random.uniform(.01, .025 * 2 ** attempt)))


class WorkerReplaced(RuntimeError):
    """A newer process owns this port."""


class SuspensionConflict(RuntimeError):
    """A terminal job cannot activate staged work."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status


def is_sqlite_busy(error: BaseException) -> bool:
    """Return whether an SQLite error is a transient writer-contention error."""
    return isinstance(error, sqlite3.OperationalError) and any(
        message in str(error).lower() for message in ("database is locked", "database is busy")
    )


def scheduler_options_114(config, *, pool):
    """Keep the 114 dispatcher and its policy API on the same concurrency settings."""
    options = {k: config[k] for k in (
        'max_concurrent_jobs_per_user', 'admin_concurrency_limit', 'resource_concurrency_limits',
        'dynamic_concurrency', 'worker_stale_seconds') if k in config}
    if pool:
        # The generic node config defaults to fixed quotas. Only the shared API pool
        # opts into borrowing, retaining its CPU, memory and worker reserve thresholds.
        dynamic = options.get('dynamic_concurrency', {})
        options['dynamic_concurrency'] = {**dynamic, 'enabled': config.get('pool_dynamic_concurrency_enabled', True)}
    return options


class DynamicConcurrency:
    """Only ordinary API jobs may borrow slots. Sample outside the SQLite writer lock."""

    def __init__(self, config, default_limit, stale_seconds):
        if not isinstance(config, dict):
            raise ValueError("dynamic_concurrency must be an object")
        self.enabled = config.get("enabled", False)
        self.base = config.get("base_limit", default_limit)
        self.burst = config.get("burst_limit", max(6, default_limit))
        self.reserved = config.get("reserved_workers", 2)
        self.min_memory = config.get("min_available_memory_gib", 6)
        self.max_cpu = config.get("max_cpu_percent", 80)
        self.resume_cpu = config.get("resume_cpu_percent", 70)
        self._cpu_paused = False
        self.max_load = config.get("max_load_per_cpu", 0.85)
        if (type(self.enabled) is not bool
                or any(type(v) is not int for v in (self.base, self.burst, self.reserved))
                or not 1 <= self.base <= self.burst <= 2147483647 or self.reserved < 0
                or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                       for v in (self.min_memory, self.max_load, self.max_cpu, self.resume_cpu))
                or not self.resume_cpu < self.max_cpu <= 100):
            raise ValueError("Invalid dynamic_concurrency settings")
        self.stale_seconds = stale_seconds
        self._next_sample = 0.0
        self._healthy = False

    def settings(self):
        return {
            "enabled": self.enabled, "base_limit": self.base, "burst_limit": self.burst,
            "reserved_workers": self.reserved, "min_available_memory_gib": self.min_memory,
            "max_load_per_cpu": self.max_load,
            "max_cpu_percent": self.max_cpu, "resume_cpu_percent": self.resume_cpu,
        }

    def healthy(self):
        now = time.monotonic()
        if now >= self._next_sample:
            try:
                # Idle workers can go a long time between claims. Measure a fresh window.
                cpu = psutil.cpu_percent(interval=0.1)
                if not 0 <= cpu <= 100:
                    raise ValueError("Invalid CPU sample")
                if cpu >= self.max_cpu:
                    self._cpu_paused = True
                elif cpu < self.resume_cpu:
                    self._cpu_paused = False
                load = psutil.getloadavg()[0] / max(1, os.cpu_count() or 1)
                self._healthy = (not self._cpu_paused and 0 <= load < self.max_load
                                 and psutil.virtual_memory().available >= self.min_memory * 2**30)
            except (OSError, psutil.Error, NotImplementedError, ValueError, TypeError):
                self._healthy = False
            self._next_sample = now + 2
        return self._healthy

    def limit(self, connection, now):
        # Reserve capacity per owner, so another user can use the last slots.
        capacity = connection.execute("""
            SELECT COUNT(*) FROM scheduler_workers AS w
            WHERE w.resource_class IN ('api', 'default') AND w.quarantine_reason IS NULL
              AND w.last_heartbeat >= ?
              AND NOT EXISTS (SELECT 1 FROM scheduler_draining_workers d WHERE d.port = w.port)
        """, (now - self.stale_seconds,)).fetchone()[0]
        return max(self.base, min(self.burst, capacity - self.reserved))


def direct_capacity(db, owner, c, now, uploads, web_uploads, *, pool=False, resume=False):
    """One admission calculation under the claim writer, shared by both entry points."""
    # Eligible Web candidates have already been considered first. A Web job can itself
    # be blocked on its owner's parked execution. Do not deadlock that continuation.
    if not resume and db.execute("SELECT 1 FROM scheduler_jobs j LEFT JOIN scheduler_direct d USING(prompt_id) "
                  "WHERE status='queued' AND d.prompt_id IS NULL AND NOT (? AND j.ingress_port=443 "
                  "AND coalesce(j.request_source,'')='api') LIMIT 1 OFFSET ?",
                  (pool,0 if pool else c['queued']-1)).fetchone():
        return False
    idle = db.execute('SELECT count(*) FROM scheduler_workers w WHERE active_prompt_id IS NULL '
                      'AND last_heartbeat>? AND quarantine_reason IS NULL '
                      'AND NOT EXISTS (SELECT 1 FROM scheduler_draining_workers d WHERE d.port=w.port)',
                      (now-(10 if pool else 60),)).fetchone()[0]
    active = db.execute("SELECT j.owner_id,d.prompt_id IS NOT NULL OR (? AND j.ingress_port=443 AND j.request_source='api') "
                        "FROM scheduler_jobs j LEFT JOIN scheduler_direct d USING(prompt_id) WHERE status='running'",(pool,)).fetchall()
    direct = [uid for uid, pid in active if pid]
    web = len(active)-len(direct)
    # A paid continuation can borrow one idle slot only when the entire pool is quiet.
    # No runnable web waiter, upload, running job or other continuation may be displaced.
    if resume and idle and not active and not uploads and not web_uploads:
        return True
    return (idle > c['workers'] and web < c['running'] and direct.count(owner) < c['user_tasks']
            and len(direct) < (1 if web else c['tasks']) and web_uploads < c['web_uploads']
            and uploads + len(direct) < c['heavy'])


class SchedulerStore:
    """A small multi-process queue shared by all ComfyUI instances."""

    def __init__(
        self,
        database: str,
        max_concurrent_jobs_per_user: int = 6,
        admin_concurrency_limit: int = 0,
        resource_concurrency_limits: dict = None,
        gpu_node_types: list = None,
        busy_timeout_ms: int = 15000,
        dynamic_concurrency: dict = None,
        worker_stale_seconds: int = 60,
        *, attach_existing: bool = False,
    ):
        self.database = os.fspath(database)
        self.max_concurrent_jobs_per_user = max(1, int(max_concurrent_jobs_per_user))
        self.admin_concurrency_limit = max(0, int(admin_concurrency_limit))
        self.resource_concurrency_limits = {
            str(name): max(1, int(limit))
            for name, limit in (resource_concurrency_limits or {}).items()
        }
        self.dynamic = DynamicConcurrency(
            {} if dynamic_concurrency is None else dynamic_concurrency,
            self.resource_concurrency_limits.get("api", self.max_concurrent_jobs_per_user),
            worker_stale_seconds,
        )
        self.gpu_node_types = {
            str(node_type) for node_type in (gpu_node_types or []) if node_type
        }
        self.busy_timeout_ms = max(1000, int(busy_timeout_ms))
        self.disk_budget = None
        self.live_pulse = None
        self._log_line_cache: dict[str, tuple[tuple[int, int], int, int]] = {}
        self._log_line_cache_lock = threading.Lock()
        if attach_existing:
            # A separate policy service must not migrate a live DB or reset reader ACLs.
            if not os.path.isfile(self.database):
                raise FileNotFoundError(self.database)
            self.user_limits()
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.database)), exist_ok=True)
        self._initialize()
        try:
            os.chmod(self.database, 0o600)
        except OSError:
            pass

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
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def mark_pool_upload(self):
        # The shared lock inode starts empty. Refresh a one-byte marker BEFORE granting
        # or extending a lease. If policy disappears the dispatcher can still wait out
        # the last possible 180 s lease. No identities or queue state are duplicated.
        fd = os.open(self.database+'.employee.lock',os.O_WRONLY|os.O_NOFOLLOW)
        with os.fdopen(fd,'wb',buffering=0) as marker:
            if marker.write(b'U')!=1:
                raise OSError('Upload marker unavailable')

    def possible_pool_upload(self, now):
        marker = os.stat(self.database+'.employee.lock',follow_symlinks=False)
        return marker.st_size>0 and now < marker.st_mtime+181

    @contextmanager
    def admission_lock(self, *, timeout=0):
        # 114 runs on one Linux host. Both services see the same jobs directory.
        # Never hold an SQLite writer across a policy call. Kernel releases on process exit.
        import fcntl
        deadline = time.monotonic()+timeout
        path = self.database+'.employee.lock'
        try:
            handle=os.open(path,os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        except OSError:
            # No API admission on missing lock access. Preserve canvas scheduling.
            yield False
            return
        with os.fdopen(handle,'r+b') as file:
            while True:
                try:
                    fcntl.flock(file,fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic()>=deadline:
                        yield False
                        return
                    time.sleep(.005)
                except OSError:
                    yield False
                    return
            yield True

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS scheduler_direct(prompt_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS scheduler_direct_turn(owner TEXT PRIMARY KEY, last_run REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS scheduler_draining_workers (port INTEGER PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS scheduler_cpu_limits (
                    owner_id TEXT PRIMARY KEY, expires REAL NOT NULL, cpu REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scheduler_user_limits (
                    owner_id TEXT PRIMARY KEY, max_jobs INTEGER NOT NULL CHECK(max_jobs > 0)
                );
                CREATE TABLE IF NOT EXISTS scheduler_cancel_requests (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT, prompt_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL, actor_id TEXT NOT NULL, is_admin INTEGER NOT NULL,
                    requested_at REAL NOT NULL, route TEXT NOT NULL, peer TEXT,
                    ingress_port INTEGER, worker_port INTEGER, previous_status TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS scheduler_cancel_prompt
                    ON scheduler_cancel_requests(prompt_id, sequence);
                CREATE TABLE IF NOT EXISTS scheduler_jobs (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    prompt_id TEXT NOT NULL UNIQUE,
                    owner_id TEXT NOT NULL,
                    client_id TEXT,
                    ingress_port INTEGER,
                    worker_port INTEGER,
                    priority REAL NOT NULL,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL,
                    concurrency_limit INTEGER NOT NULL,
                    submitted_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    heartbeat_at REAL,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS scheduler_jobs_status_priority
                    ON scheduler_jobs(status, priority, sequence);
                CREATE INDEX IF NOT EXISTS scheduler_jobs_owner_status
                    ON scheduler_jobs(owner_id, status);
                CREATE INDEX IF NOT EXISTS scheduler_jobs_client
                    ON scheduler_jobs(client_id, sequence);

                CREATE TABLE IF NOT EXISTS scheduler_workers (
                    port INTEGER PRIMARY KEY,
                    pid INTEGER NOT NULL,
                    active_prompt_id TEXT,
                    last_heartbeat REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scheduler_assets (
                    asset_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    prompt_id TEXT,
                    worker_port INTEGER,
                    file_path TEXT,
                    data TEXT,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS scheduler_assets_owner
                    ON scheduler_assets(owner_id, updated_at DESC);

                CREATE TABLE IF NOT EXISTS scheduler_job_logs (
                    prompt_id TEXT PRIMARY KEY,
                    worker_port INTEGER,
                    log_file TEXT NOT NULL,
                    start_offset INTEGER NOT NULL,
                    end_offset INTEGER NOT NULL,
                    start_line INTEGER,
                    end_line INTEGER,
                    content BLOB NOT NULL,
                    content_bytes INTEGER NOT NULL,
                    truncated INTEGER NOT NULL DEFAULT 0,
                    captured_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS scheduler_api_logs (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    prompt_id TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    client TEXT NOT NULL,
                    method TEXT NOT NULL,
                    url TEXT NOT NULL,
                    request_headers TEXT NOT NULL,
                    request_body BLOB,
                    response_status INTEGER,
                    response_headers TEXT NOT NULL,
                    response_body BLOB,
                    error TEXT
                );
                CREATE INDEX IF NOT EXISTS scheduler_api_logs_prompt
                    ON scheduler_api_logs(prompt_id, sequence);
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            try:
                self._ensure_column(
                    connection,
                    "scheduler_jobs",
                    "resource_class",
                    "TEXT NOT NULL DEFAULT 'default'",
                )
                self._ensure_column(
                    connection,
                    "scheduler_workers",
                    "resource_class",
                    "TEXT NOT NULL DEFAULT 'default'",
                )
                for table in ("scheduler_jobs", "scheduler_workers"):
                    self._ensure_column(connection, table, "worker_epoch", "TEXT")
                    self._ensure_column(connection, table, "claim_id", "TEXT")
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS scheduler_late_results(
                        prompt_id TEXT NOT NULL, claim_id TEXT NOT NULL, worker_port INTEGER NOT NULL,
                        reported_status TEXT NOT NULL, received_at REAL NOT NULL,
                        PRIMARY KEY(prompt_id, claim_id, worker_port))
                """)
                self._ensure_column(connection, "scheduler_workers", "registered_at", "REAL")
                self._ensure_column(connection, "scheduler_workers", "quarantine_reason", "TEXT")
                self._ensure_column(connection, "scheduler_workers", "quarantine_epoch", "TEXT")
                self._ensure_column(connection, "scheduler_jobs", "log_file", "TEXT")
                self._ensure_column(connection, "scheduler_jobs", "disk_wait", "TEXT")
                # Older submissions have no reliable admin flag, so retain their fixed cap.
                for column in ("request_source", "retry_source"):
                    self._ensure_column(connection, "scheduler_jobs", column, "TEXT")
                self._ensure_column(connection, "scheduler_jobs", "api_burst_eligible", "INTEGER NOT NULL DEFAULT 0")
                self._ensure_column(
                    connection, "scheduler_api_logs", "repeat_count", "INTEGER NOT NULL DEFAULT 0"
                )
                self._ensure_column(connection, "scheduler_api_logs", "last_repeat_at", "REAL")
                self._ensure_column(
                    connection, "scheduler_jobs", "wait_round", "INTEGER NOT NULL DEFAULT 0"
                )
                self._ensure_column(
                    connection, "scheduler_jobs", "log_start_offset", "INTEGER"
                )
                self._ensure_column(
                    connection, "scheduler_jobs", "log_end_offset", "INTEGER"
                )
                self._ensure_column(
                    connection, "scheduler_jobs", "log_start_line", "INTEGER"
                )
                self._ensure_column(
                    connection, "scheduler_jobs", "log_end_line", "INTEGER"
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS scheduler_jobs_resource_status
                    ON scheduler_jobs(resource_class, status, priority, sequence)
                    """
                )
                self._classify_legacy_queued_jobs(connection)
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection, table: str, column: str, definition: str
    ) -> None:
        columns = {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in columns:
            connection.execute(
                f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
            )

    def _classify_legacy_queued_jobs(self, connection: sqlite3.Connection) -> None:
        if not self.gpu_node_types:
            return
        rows = connection.execute(
            """
            SELECT prompt_id, payload, concurrency_limit
            FROM scheduler_jobs
            WHERE status = ? AND resource_class = 'default'
            """,
            (QUEUED,),
        ).fetchall()
        for row in rows:
            resource_class = self.classify_item(self._decode_item(row["payload"]))
            limit = int(row["concurrency_limit"])
            if limit:
                limit = self.resource_concurrency_limits.get(resource_class, limit)
            connection.execute(
                """
                UPDATE scheduler_jobs
                SET resource_class = ?, concurrency_limit = ?
                WHERE prompt_id = ? AND status = ? AND resource_class = 'default'
                """,
                (resource_class, limit, row["prompt_id"], QUEUED),
            )

    def classify_item(self, item: tuple) -> str:
        if not self.gpu_node_types:
            return "default"
        prompt = item[2] if len(item) > 2 and isinstance(item[2], dict) else {}
        for node in prompt.values():
            if (
                isinstance(node, dict)
                and str(node.get("class_type") or "") in self.gpu_node_types
            ):
                return "gpu"
        return "api"

    @staticmethod
    def _encode_item(item: tuple) -> str:
        if not isinstance(item, tuple) or len(item) < 6:
            raise ValueError("ComfyUI queue item must contain at least six fields")
        return json.dumps(list(item[:6]), ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _decode_item(payload: str) -> tuple:
        value = json.loads(payload)
        if not isinstance(value, list) or len(value) != 6:
            raise ValueError("Invalid scheduler queue payload")
        return tuple(value)

    def limit_hot_owners(self, usage):
        now = time.time()
        with closing(self._connect()) as db:
            db.execute('PRAGMA busy_timeout=200')
            for owner, cpu in usage.items():
                if cpu <= 40 or db.execute('SELECT 1 FROM scheduler_cpu_limits WHERE owner_id=? AND expires>?',
                                           (owner, now + 100)).fetchone():
                    continue
                db.execute('INSERT OR REPLACE INTO scheduler_cpu_limits VALUES (?, ?, ?)', (owner, now + 120, cpu))

    def cpu_limit_seconds(self, owner):
        with closing(self._connect()) as db:
            db.execute('PRAGMA busy_timeout=100')
            row = db.execute('SELECT expires FROM scheduler_cpu_limits WHERE owner_id=?', (owner,)).fetchone()
            return max(0, math.ceil(row[0] - time.time())) if row else 0

    def user_limits(self):
        with closing(self._connect()) as db:
            return dict(db.execute("SELECT owner_id, max_jobs FROM scheduler_user_limits"))

    def set_user_limit(self, owner_id, limit):
        with closing(self._connect()) as db:
            if limit is None:
                db.execute("DELETE FROM scheduler_user_limits WHERE owner_id=?", (owner_id,))
            elif type(limit) is int and 1 <= limit <= 2147483647:
                db.execute("INSERT OR REPLACE INTO scheduler_user_limits VALUES (?, ?)", (owner_id, limit))
            else:
                raise ValueError("Invalid concurrency limit")

    def enqueue(
        self,
        item: tuple,
        owner_id: str,
        ingress_port: int,
        concurrency_exempt: bool = False,
        resource_class: str = None,
        request_source: Optional[str] = None,
        direct_owner: Optional[str] = None,
    ) -> None:
        prompt_id = str(item[1])
        extra_data = item[3] if isinstance(item[3], dict) else {}
        client_id = str(extra_data.get("client_id") or "") or None
        resource_class = str(resource_class or self.classify_item(item))
        limit = (
            self.admin_concurrency_limit
            if concurrency_exempt
            else self.resource_concurrency_limits.get(
                resource_class, self.max_concurrent_jobs_per_user
            )
        )
        now = time.time()
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if direct_owner is not None:
                    if not owner_id or owner_id != direct_owner or request_source != 'api':
                        raise ValueError('Invalid direct submission identity')
                    self.resource_gate.reserve_prompt(connection, owner_id, prompt_id)
                connection.execute(
                    """
                    INSERT INTO scheduler_jobs (
                        prompt_id, owner_id, client_id, ingress_port, priority,
                        payload, status, concurrency_limit, resource_class,
                        submitted_at, api_burst_eligible, request_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        prompt_id,
                        owner_id or "",
                        client_id,
                        int(ingress_port or 0),
                        float(item[0]),
                        self._encode_item(item),
                        QUEUED,
                        limit,
                        resource_class,
                        now,
                        int(resource_class == "api" and not concurrency_exempt and direct_owner is None),
                        request_source if request_source in ("web", "api", "internal") else None,
                    ),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def _lost_log_positions(self, db, *, port=None, stale_before=None):
        """Read candidate log ranges without a SQLite writer reservation."""
        rows = db.execute("""
            SELECT j.prompt_id,j.claim_id,j.log_file,j.log_start_offset
            FROM scheduler_jobs j LEFT JOIN scheduler_workers w
              ON w.port=j.worker_port AND w.active_prompt_id=j.prompt_id
            WHERE j.status=? AND j.log_file IS NOT NULL AND (
              j.worker_port=? OR w.last_heartbeat < ? OR
              (w.port IS NULL AND COALESCE(j.heartbeat_at,j.started_at) < ?))
            LIMIT 64
        """, (RUNNING, port, stale_before, time.time() - 600 if port is None else None)).fetchall()
        positions = {}
        for row in rows:
            _, offset, line = self._log_position(row["log_file"])
            if offset is not None and offset >= (row["log_start_offset"] or 0):
                positions[row["prompt_id"], row["claim_id"]] = offset, line
        return positions

    def register_worker(
        self, port: int, pid: int, resource_class: str = "default",
        *, worker_epoch=None, started_at=None
    ) -> None:
        now = time.time()
        resource_class = str(resource_class or "default")
        with closing(self._connect()) as connection:
            positions = self._lost_log_positions(connection, port=port)
            connection.execute("BEGIN IMMEDIATE")
            try:
                now = time.time()
                old = connection.execute(
                    "SELECT pid, active_prompt_id, worker_epoch, registered_at, claim_id FROM scheduler_workers WHERE port = ?",
                    (int(port),),
                ).fetchone()
                if old and old["worker_epoch"]:
                    if old["worker_epoch"] == worker_epoch and old["pid"] == int(pid):
                        connection.execute("COMMIT")
                        return
                    if not worker_epoch or started_at is None or started_at <= old["registered_at"]:
                        raise WorkerReplaced(port)
                    if old["pid"] != int(pid) and os.name == "posix":
                        try:
                            os.kill(old["pid"], 0)
                        except ProcessLookupError:
                            pass
                        else:
                            raise WorkerReplaced(port)
                if old and old["active_prompt_id"] and (old["pid"] != int(pid) or worker_epoch):
                    log_end_offset, log_end_line = positions.get(
                        (old["active_prompt_id"], old["claim_id"]), (None, None))
                    connection.execute(
                        """
                        UPDATE scheduler_jobs
                        SET status = ?, finished_at = ?, error = ?,
                            log_end_offset = ?, log_end_line = ?
                        WHERE prompt_id = ? AND status = ? AND worker_port = ?
                            AND worker_epoch IS ? AND claim_id IS ?
                        """,
                        (
                            WORKER_LOST,
                            now,
                            "Worker process restarted before the task completed",
                            log_end_offset,
                            log_end_line,
                            old["active_prompt_id"],
                            RUNNING, int(port), old["worker_epoch"], old["claim_id"],
                        ),
                    )
                connection.execute(
                    """
                    INSERT INTO scheduler_workers(
                        port, pid, active_prompt_id, last_heartbeat, resource_class, worker_epoch, registered_at
                    ) VALUES (?, ?, NULL, ?, ?, ?, ?)
                    ON CONFLICT(port) DO UPDATE SET
                        pid = excluded.pid,
                        worker_epoch = excluded.worker_epoch,
                        registered_at = excluded.registered_at,
                        claim_id = NULL,
                        active_prompt_id = NULL,
                        last_heartbeat = excluded.last_heartbeat,
                        resource_class = excluded.resource_class
                    """,
                    (int(port), int(pid), now, resource_class, worker_epoch, started_at or now),
                )
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    @staticmethod
    def _worker(connection, port, pid, worker_epoch):
        worker = connection.execute(
            "SELECT pid, worker_epoch, active_prompt_id, quarantine_reason FROM scheduler_workers WHERE port=?", (port,)
        ).fetchone()
        if worker is None:
            if worker_epoch:
                raise WorkerReplaced(port)
        elif worker["pid"] != int(pid) or worker["worker_epoch"] != worker_epoch:
            raise WorkerReplaced(port)
        return worker

    def quarantine(self, port, pid, worker_epoch, reason):
        if not worker_epoch or reason not in ("dead", "blocked", "identity_conflict"):
            raise ValueError("Invalid worker quarantine")
        with closing(self._connect()) as db:
            return db.execute(
                "UPDATE scheduler_workers SET quarantine_reason=?, quarantine_epoch=? "
                "WHERE port=? AND pid=? AND worker_epoch=? AND quarantine_reason IS NULL",
                (reason, worker_epoch, port, pid, worker_epoch),
            ).rowcount == 1

    def quarantine_reason(self, port):
        with closing(self._connect()) as db:
            row = db.execute("SELECT quarantine_reason FROM scheduler_workers WHERE port=?", (port,)).fetchone()
            return row[0] if row else None

    def heartbeat(
        self,
        port: int,
        pid: int,
        stale_seconds: int,
        resource_class: str = "default",
        *, worker_epoch=None, job_refresh_seconds=0,
    ) -> list[str]:
        now = time.time()
        resource_class = str(resource_class or "default")
        lost = []
        with closing(self._connect()) as connection:
            # Never wait on the filesystem while holding the scheduler writer lock.
            cutoff = now - max(1, int(stale_seconds))
            positions = self._lost_log_positions(connection, stale_before=cutoff)
            candidates = connection.execute("""
                SELECT port,pid,registered_at,worker_epoch,claim_id,active_prompt_id,last_heartbeat,quarantine_reason
                FROM scheduler_workers WHERE last_heartbeat < ? AND active_prompt_id IS NOT NULL AND port != ?
            """, (cutoff, int(port))).fetchall()
            stale = [w for w in candidates if not (self.live_pulse and self.live_pulse(dict(w), time.time()))]
            # A blocked writer will retry on the next beat with fresh observations.
            try:
                retries = _begin_heartbeat(connection)
            except sqlite3.OperationalError as exc:
                if is_sqlite_busy(exc) and __package__ and hasattr(connection, '_transaction'):
                    from .sqlite_metrics import heartbeat_outcome
                    heartbeat_outcome(False, True)
                raise
            try:
                now = time.time()
                worker = self._worker(connection, port, pid, worker_epoch)
                connection.execute(
                    """
                    INSERT INTO scheduler_workers(
                        port, pid, active_prompt_id, last_heartbeat, resource_class
                    ) VALUES (?, ?, NULL, ?, ?)
                    ON CONFLICT(port) DO UPDATE SET
                        pid = excluded.pid,
                        last_heartbeat = excluded.last_heartbeat,
                        resource_class = excluded.resource_class
                    """,
                    (int(port), int(pid), now, resource_class),
                )
                # Worker liveness is always fresh. Avoid rewriting a potentially
                # multi-MB payload on every tick; the orphan grace is 600s.
                if worker and worker['active_prompt_id'] is not None:
                    connection.execute("""
                        UPDATE scheduler_jobs SET heartbeat_at=?
                        WHERE prompt_id=? AND status=? AND worker_port=? AND worker_epoch IS ?
                          AND (heartbeat_at IS NULL OR heartbeat_at<=? OR heartbeat_at>?)
                          AND claim_id IS (SELECT claim_id FROM scheduler_workers WHERE port=?)
                    """, (now, worker['active_prompt_id'], RUNNING, int(port), worker_epoch,
                          now - min(15, max(0, job_refresh_seconds)), now, int(port)))
                for worker in stale:
                    # A heartbeat, replacement or another claim may have won the write race.
                    if not connection.execute("""
                        SELECT 1 FROM scheduler_workers WHERE port=:port AND pid=:pid AND registered_at IS :registered_at
                        AND worker_epoch IS :worker_epoch AND claim_id IS :claim_id
                        AND active_prompt_id=:active_prompt_id AND last_heartbeat=:last_heartbeat
                    """, dict(worker)).fetchone():
                        continue
                    prompt_id = worker["active_prompt_id"]
                    log_end_offset, log_end_line = positions.get(
                        (worker["active_prompt_id"], worker["claim_id"]), (None, None))
                    updated = connection.execute(
                        """
                        UPDATE scheduler_jobs
                        SET status = ?, finished_at = ?, error = ?,
                            log_end_offset = ?, log_end_line = ?
                        WHERE prompt_id = ? AND status = ? AND worker_port = ?
                            AND worker_epoch IS ? AND claim_id IS ?
                        """,
                        (
                            WORKER_LOST,
                            now,
                            f"Worker on port {worker['port']} stopped reporting heartbeats",
                            log_end_offset,
                            log_end_line,
                            prompt_id,
                            RUNNING,
                            worker["port"],
                            worker["worker_epoch"],
                            worker["claim_id"],
                        ),
                    ).rowcount
                    if updated:
                        lost.append(prompt_id)
                    connection.execute(
                        "UPDATE scheduler_workers SET active_prompt_id = NULL, claim_id = NULL WHERE port = ?",
                        (worker["port"],),
                    )
                lost.extend(self._reap_orphaned_jobs(connection, now, positions))
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise
            if retries and __package__ and hasattr(connection, '_transaction'):
                from .sqlite_metrics import heartbeat_outcome
                heartbeat_outcome(True, False)
        return lost

    def _reap_orphaned_jobs(self, connection, now: float, positions, grace_seconds: float = 600) -> list[str]:
        """Close RUNNING jobs that no worker claims any more.

        A job is written as RUNNING and attached to its worker in one
        transaction, so a RUNNING job with no worker pointing at it can only
        be a leftover from an older process or a crashed instance. Those rows
        still count against the owner's concurrency limit, which would leave
        that user one slot short until the end of time.

        The grace period starts from the last time a worker confirmed the job
        was alive, never from when the job started: a video generation may
        legitimately run for half an hour, and ``started_at`` says nothing
        about whether it is still going.
        """
        rows = connection.execute(
            """
            SELECT job.prompt_id, job.claim_id
            FROM scheduler_jobs AS job
            WHERE job.status = ?
              AND COALESCE(job.heartbeat_at, job.started_at) < ?
              AND NOT EXISTS (
                  SELECT 1
                  FROM scheduler_workers AS worker
                  WHERE worker.active_prompt_id = job.prompt_id
              ) LIMIT 64
            """,
            (RUNNING, now - max(0, float(grace_seconds))),
        ).fetchall()
        reaped = []
        for row in rows:
            log_end_offset, log_end_line = positions.get((row["prompt_id"], row["claim_id"]), (None, None))
            updated = connection.execute(
                """
                UPDATE scheduler_jobs
                SET status = ?, finished_at = ?, error = ?,
                    log_end_offset = ?, log_end_line = ?
                WHERE prompt_id = ? AND status = ?
                """,
                (
                    WORKER_LOST,
                    now,
                    "No worker reported this job as active",
                    log_end_offset,
                    log_end_line,
                    row["prompt_id"],
                    RUNNING,
                ),
            ).rowcount
            if updated:
                reaped.append(row["prompt_id"])
        return reaped

    def _line_at_offset(self, path: str, offset: int) -> int:
        with self._log_line_cache_lock:
            try:
                with open(path, "rb") as log:
                    info = os.fstat(log.fileno())
                    identity = (info.st_dev, info.st_ino)
                    cached, cached_offset, newline_count = self._log_line_cache.get(path, (None, 0, 0))
                    if cached != identity or cached_offset > offset:
                        cached_offset, newline_count = 0, 0
                    log.seek(cached_offset)
                    remaining = offset - cached_offset
                    while remaining:
                        chunk = log.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        newline_count += chunk.count(b"\n")
                        cached_offset += len(chunk)
                        remaining -= len(chunk)
            except OSError:
                return 1
            self._log_line_cache[path] = (identity, cached_offset, newline_count)
            return newline_count + 1

    def _log_position(
        self, log_file: str
    ) -> tuple[Optional[str], Optional[int], Optional[int]]:
        if not log_file:
            return None, None, None
        path = os.path.abspath(os.fspath(log_file))
        try:
            offset = os.path.getsize(path)
            return path, offset, self._line_at_offset(path, offset)
        except OSError:
            return path, 0, 1

    def claim(
        self,
        port: int,
        pid: int,
        resource_class: str = "default",
        log_file: str = "",
        *, worker_epoch=None, with_claim=False, respect_draining=False, count_inflight=False,
    ) -> Optional[tuple]:
        """Claim the first eligible job and return its ComfyUI queue tuple."""
        now = time.time()
        resource_class = str(resource_class or "default")
        log_path, log_offset, log_line = self._log_position(log_file)
        with closing(self._connect()) as connection:
            # Empty 200 ms polls need no write. Registration and heartbeats have their own path.
            if with_claim and not connection.execute(
                    "SELECT 1 FROM scheduler_jobs WHERE status=? LIMIT 1", (QUEUED,)).fetchone():
                if self._worker(connection, port, pid, worker_epoch):
                    return None
            dynamic = self.dynamic.enabled and resource_class in ("api", "default")
            gate = getattr(self, 'resource_gate', None)
            emergency = gate and gate.emergency()
            can_borrow = dynamic and not (gate and (gate.blocked or gate.transfer_stop())) and self.dynamic.healthy()
            connection.execute("BEGIN IMMEDIATE")
            try:
                now = time.time()
                worker = self._worker(connection, port, pid, worker_epoch)
                if respect_draining and connection.execute(
                        "SELECT 1 FROM scheduler_draining_workers WHERE port=?", (int(port),)).fetchone():
                    connection.execute("COMMIT")
                    return None
                if worker and worker["quarantine_reason"]:
                    connection.execute("COMMIT")
                    return None
                if worker and worker["active_prompt_id"]:
                    active = connection.execute(
                        "SELECT status FROM scheduler_jobs WHERE prompt_id = ?",
                        (worker["active_prompt_id"],),
                    ).fetchone()
                    if active and active["status"] == RUNNING:
                        connection.execute("COMMIT")
                        return None

                api_limit = self.dynamic.limit(connection, now) if can_borrow else self.dynamic.base
                candidates = connection.execute(
                    """
                    WITH candidate AS (
                        SELECT job.prompt_id, job.owner_id, job.priority, job.sequence, job.wait_round, job.ingress_port, job.request_source,
                               (d.prompt_id IS NOT NULL OR (? AND job.ingress_port=443 AND job.request_source='api')) AS direct, COALESCE(turn.last_run, 0) AS last_run,
                               CASE WHEN ? AND job.ingress_port=443 AND job.request_source='api' THEN (
                                   SELECT count(*) FROM scheduler_jobs a WHERE a.owner_id=job.owner_id
                                   AND a.status='running' AND a.ingress_port=443 AND a.request_source='api'
                               ) ELSE 0 END AS employee_running,
                               CASE WHEN hot.owner_id IS NOT NULL THEN 1 ELSE COALESCE(limits.max_jobs, CASE WHEN ? AND job.api_burst_eligible = 1
                                   AND job.resource_class = 'api' THEN ? ELSE job.concurrency_limit END) END AS effective_limit,
                               (
                                   SELECT COUNT(*)
                                   FROM scheduler_jobs AS active
                                   WHERE active.owner_id = job.owner_id
                                     AND (active.status = ? OR (? AND COALESCE(job.wait_round,0)=0
                                          AND (active.status='waiting' OR
                                               (active.status='queued' AND COALESCE(active.wait_round,0)>0))))
                                     AND (hot.owner_id IS NOT NULL OR limits.max_jobs IS NOT NULL
                                          OR active.resource_class = job.resource_class)
                               ) AS owner_active
                        FROM scheduler_jobs AS job
                        LEFT JOIN scheduler_direct d ON d.prompt_id=job.prompt_id
                        LEFT JOIN scheduler_direct_turn turn ON (d.prompt_id IS NOT NULL OR
                            (? AND job.ingress_port=443 AND job.request_source='api')) AND turn.owner=job.owner_id
                        LEFT JOIN scheduler_user_limits AS limits ON limits.owner_id = job.owner_id
                        LEFT JOIN scheduler_cpu_limits AS hot ON hot.owner_id=job.owner_id AND hot.expires>?
                        WHERE job.status = ?
                          AND (NOT ? OR job.started_at IS NOT NULL)
                          AND (
                            ? = 'default'
                            OR job.resource_class = 'default'
                            OR job.resource_class = ?
                          )
                    )
                    SELECT *
                    FROM candidate
                    WHERE candidate.effective_limit = 0
                       OR candidate.owner_active < candidate.effective_limit
                    ORDER BY candidate.direct, candidate.employee_running, candidate.last_run, candidate.owner_active ASC,
                             candidate.priority ASC,
                             candidate.sequence ASC
                    LIMIT 100
                    """,
                    (with_claim,with_claim,dynamic,api_limit,RUNNING,bool(count_inflight),with_claim,now,QUEUED,
                     bool(emergency),resource_class,resource_class),
                ).fetchall()
                row = None
                for candidate in candidates:
                    if candidate['direct']:
                        if candidate['ingress_port'] == 443 and candidate['request_source'] == 'api' and with_claim:
                            guard = getattr(self, 'pool_guard', None)
                            if not guard or not guard.allow(connection, candidate, now):
                                continue
                        elif not gate or not gate.can_claim(connection, candidate['owner_id']):
                            continue
                    if self.disk_budget is None or self.disk_budget.admit(connection, candidate['prompt_id']):
                        row = candidate
                        break
                if not row and with_claim and worker:
                    # A throttled queue can stay nonempty for minutes. The heartbeat owns liveness.
                    connection.execute("COMMIT")
                    return None
                if not row:
                    connection.execute(
                        """
                        INSERT INTO scheduler_workers(
                            port, pid, active_prompt_id, last_heartbeat, resource_class
                        ) VALUES (?, ?, NULL, ?, ?)
                        ON CONFLICT(port) DO UPDATE SET
                            pid = excluded.pid,
                            last_heartbeat = excluded.last_heartbeat,
                            resource_class = excluded.resource_class
                        """,
                        (int(port), int(pid), now, resource_class),
                    )
                    connection.execute("COMMIT")
                    return None

                claim_id = uuid.uuid4().hex if with_claim else None
                updated = connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET claim_id = ?, worker_epoch = ?, status = ?, worker_port = ?, started_at = COALESCE(started_at, ?), heartbeat_at = ?,
                        log_file = ?, log_start_offset = ?, log_end_offset = NULL,
                        log_start_line = ?, log_end_line = NULL
                    WHERE prompt_id = ? AND status = ?
                    """,
                    (
                        claim_id,
                        worker_epoch,
                        RUNNING,
                        int(port),
                        now,
                        now,
                        log_path,
                        log_offset,
                        log_line,
                        row["prompt_id"],
                        QUEUED,
                    ),
                ).rowcount
                if updated != 1:
                    connection.execute("ROLLBACK")
                    return None
                connection.execute(
                    """
                    INSERT INTO scheduler_workers(
                        port, pid, active_prompt_id, last_heartbeat, resource_class, claim_id
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(port) DO UPDATE SET
                        pid = excluded.pid,
                        active_prompt_id = excluded.active_prompt_id,
                        claim_id = excluded.claim_id,
                        last_heartbeat = excluded.last_heartbeat,
                        resource_class = excluded.resource_class
                    """,
                    (int(port), int(pid), row["prompt_id"], now, resource_class, claim_id),
                )
                if row['direct']:
                    connection.execute('INSERT OR REPLACE INTO scheduler_direct_turn VALUES(?,?)', (row['owner_id'], now))
                # Only fetch the winning payload. Other queued workflows may contain large media.
                payload = connection.execute(
                    "SELECT payload FROM scheduler_jobs WHERE prompt_id = ?", (row["prompt_id"],)
                ).fetchone()[0]
                connection.execute("COMMIT")
                item = self._decode_item(payload) + (row["owner_id"],)
                return (item, claim_id) if with_claim else item
            except Exception:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def complete(
        self,
        prompt_id: str,
        worker_port: int,
        succeeded: bool,
        error: str = "",
        log_file: str = "",
        *, claim_id=None, interrupted=False, writer_wait=0,
    ) -> bool:
        now = time.time()
        status = CANCELLED if interrupted else COMPLETED if succeeded else FAILED
        log_path, log_offset, log_line = self._log_position(log_file)
        excerpt = None
        start_offset = None
        start_line = None
        if log_path and log_offset is not None:
            with closing(self._connect()) as lookup:
                log_row = lookup.execute(
                    """
                    SELECT log_start_offset, log_start_line
                    FROM scheduler_jobs WHERE prompt_id = ?
                    """,
                    (prompt_id,),
                ).fetchone()
            if log_row and log_row["log_start_offset"] is not None:
                start_offset = int(log_row["log_start_offset"])
                start_line = log_row["log_start_line"]
                byte_count = max(0, int(log_offset) - start_offset)
                try:
                    with open(log_path, "rb") as log:
                        log.seek(start_offset)
                        excerpt = log.read(byte_count)
                except OSError:
                    excerpt = None
        with closing(self._connect()) as connection:
            # Only retry acquiring the writer. Never replay a callback or an ambiguous commit.
            deadline = time.monotonic() + writer_wait
            while True:
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as busy:
                    if not is_sqlite_busy(busy) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.1)
            try:
                changed = connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET status = ?, finished_at = ?, error = ?,
                        log_file = COALESCE(log_file, ?),
                        log_end_offset = ?, log_end_line = ?
                    WHERE prompt_id = ? AND status = ? AND worker_port = ? AND claim_id IS ?
                      AND EXISTS (SELECT 1 FROM scheduler_workers w WHERE w.port=scheduler_jobs.worker_port
                          AND w.active_prompt_id=scheduler_jobs.prompt_id AND w.claim_id IS scheduler_jobs.claim_id
                          AND w.worker_epoch IS scheduler_jobs.worker_epoch)
                    """,
                    (
                        status,
                        now,
                        error or None,
                        log_path,
                        log_offset,
                        log_line,
                        prompt_id,
                        RUNNING,
                        int(worker_port),
                        claim_id,
                    ),
                ).rowcount
                if not changed:
                    connection.execute(
                        "INSERT OR IGNORE INTO scheduler_late_results VALUES (?,?,?,?,?)",
                        (prompt_id, claim_id or "", int(worker_port), status, now),
                    )
                    connection.execute("COMMIT")
                    return False
                if excerpt is not None:
                    connection.execute(
                        """
                        INSERT INTO scheduler_job_logs(
                            prompt_id, worker_port, log_file,
                            start_offset, end_offset, start_line, end_line,
                            content, content_bytes, truncated, captured_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(prompt_id) DO UPDATE SET
                            worker_port = excluded.worker_port,
                            log_file = excluded.log_file,
                            start_offset = excluded.start_offset,
                            end_offset = excluded.end_offset,
                            start_line = excluded.start_line,
                            end_line = excluded.end_line,
                            content = excluded.content,
                            content_bytes = excluded.content_bytes,
                            truncated = excluded.truncated,
                            captured_at = excluded.captured_at
                        """,
                        (
                            prompt_id,
                            int(worker_port),
                            log_path,
                            start_offset,
                            int(log_offset),
                            start_line,
                            log_line,
                            excerpt,
                            len(excerpt),
                            0,
                            now,
                        ),
                    )
                connection.execute(
                    """
                    UPDATE scheduler_workers
                    SET active_prompt_id = NULL, claim_id = NULL, last_heartbeat = ?
                    WHERE port = ? AND active_prompt_id = ?
                    """,
                    (now, int(worker_port), prompt_id),
                )
                connection.execute("COMMIT")
                return True
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def get_job_log(self, prompt_id: str) -> Optional[dict]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_job_logs WHERE prompt_id = ?", (prompt_id,)
            ).fetchone()
        return dict(row) if row else None

    def record_api_call(self, **record) -> int:
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                INSERT INTO scheduler_api_logs(
                    prompt_id, recorded_at, client, method, url,
                    request_headers, request_body, response_status,
                    response_headers, response_body, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record["prompt_id"],
                    record["recorded_at"],
                    record["client"],
                    record["method"],
                    record["url"],
                    record["request_headers"],
                    record.get("request_body"),
                    record.get("response_status"),
                    record["response_headers"],
                    record.get("response_body"),
                    record.get("error"),
                ),
            )
            return cursor.lastrowid

    def record_api_repeat(self, sequence: int, recorded_at: float) -> bool:
        """Count one more identical answer on an existing log row."""
        with closing(self._connect()) as connection:
            return bool(connection.execute(
                "UPDATE scheduler_api_logs SET repeat_count = COALESCE(repeat_count, 0) + 1, "
                "last_repeat_at = ? WHERE sequence = ?",
                (recorded_at, int(sequence)),
            ).rowcount)

    def get_api_logs(self, prompt_id: str) -> list[dict]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                "SELECT * FROM scheduler_api_logs WHERE prompt_id = ? ORDER BY sequence",
                (prompt_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_cancel_requests(self, actor_id, admin, route, peer, port, prompt_ids, statuses=()):
        """Record authorized targets at ingress. A request alone does not prove interruption."""
        if not actor_id:
            return
        params = (actor_id, int(admin), time.time(), route, peer, port, int(admin), actor_id)
        sql = """INSERT INTO scheduler_cancel_requests
                 (prompt_id,owner_id,actor_id,is_admin,requested_at,route,peer,ingress_port,worker_port,previous_status)
                 SELECT prompt_id,owner_id,?,?,?,?,?,?,worker_port,status FROM scheduler_jobs
                 WHERE (? OR owner_id=?) AND """
        with closing(self._connect()) as db, db:
            if statuses:
                db.execute(sql + "status IN (" + ",".join("?" for _ in statuses) + ")", params + tuple(statuses))
            else:
                db.execute("BEGIN IMMEDIATE")
                db.executemany(sql + "prompt_id=?", (params + (pid,) for pid in dict.fromkeys(prompt_ids)))

    def cancel(self, prompt_id: str, owner_id: str = None, admin: bool = False) -> bool:
        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT owner_id, status FROM scheduler_jobs WHERE prompt_id = ?",
                    (prompt_id,),
                ).fetchone()
                if (
                    not row
                    or row["status"] not in (QUEUED, WAITING)
                    or (not admin and row["owner_id"] != (owner_id or ""))
                ):
                    connection.execute("COMMIT")
                    return False
                connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET status = ?, finished_at = ?
                    WHERE prompt_id = ? AND status = ?
                    """,
                    (CANCELLED, time.time(), prompt_id, row["status"]),
                )
                connection.execute("COMMIT")
                return True
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def cancel_all(self, owner_id: str = None, admin: bool = False) -> int:
        now = time.time()
        with closing(self._connect()) as connection:
            if admin:
                result = connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET status = ?, finished_at = ?
                    WHERE status IN (?, ?)
                    """,
                    (CANCELLED, now, QUEUED, WAITING),
                )
            else:
                result = connection.execute(
                    """
                    UPDATE scheduler_jobs
                    SET status = ?, finished_at = ?
                    WHERE status IN (?, ?) AND owner_id = ?
                    """,
                    (CANCELLED, now, QUEUED, WAITING, owner_id or ""),
                )
        return result.rowcount

    def visible_count(self, owner_id=None, admin=False):
        sql = "SELECT COUNT(*) FROM scheduler_jobs WHERE status IN (?,?,?)"
        params = (RUNNING, QUEUED, WAITING)
        if not admin:
            sql += " AND owner_id=?"
            params += (owner_id or "",)
        with closing(self._connect()) as connection:
            return connection.execute(sql, params).fetchone()[0]

    def visible_items(self, owner_id: str = None, admin: bool = False) -> tuple[list, list]:
        where = "status IN (?, ?, ?)"
        params: list = [RUNNING, QUEUED, WAITING]
        if not admin:
            where += " AND owner_id = ?"
            params.append(owner_id or "")
        with closing(self._connect()) as connection:
            rows = connection.execute(
                f"""
                SELECT payload, owner_id, status, disk_wait
                FROM scheduler_jobs
                WHERE {where}
                ORDER BY priority ASC, sequence ASC
                """,
                tuple(params),
            ).fetchall()
        running = []
        queued = []
        for row in rows:
            item = self._decode_item(row["payload"])
            if row['disk_wait']:
                item[3]['disk_wait'] = row['disk_wait']
            (running if row["status"] == RUNNING else queued).append(item)
        return running, queued

    def delete_matching(
        self,
        predicate: Callable[[tuple], bool],
        owner_id: str,
        admin: bool,
    ) -> bool:
        with closing(self._connect()) as connection:
            query = "SELECT prompt_id, payload, owner_id FROM scheduler_jobs WHERE status IN (?, ?)"
            params: list = [QUEUED, WAITING]
            if not admin:
                query += " AND owner_id = ?"
                params.append(owner_id or "")
            query += " ORDER BY priority ASC, sequence ASC"
            rows = connection.execute(query, tuple(params)).fetchall()
        for row in rows:
            item = self._decode_item(row["payload"])
            if predicate(item) and self.cancel(row["prompt_id"], owner_id, admin):
                return True
        return False

    def get_job(self, prompt_id: str) -> Optional[dict]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_jobs WHERE prompt_id = ?", (prompt_id,)
            ).fetchone()
        return dict(row) if row else None

    def suspend(self, prompt_id: str, port: int, *, claim_id=None, keep_last_port=False) -> None:
        """Drop the execution lease. A reporting-only last port never owns a waiting job."""
        with closing(self._connect()) as connection:
            connection.execute('BEGIN IMMEDIATE')
            try:
                changed = connection.execute(
                    "UPDATE scheduler_jobs SET status=?,worker_port=?,heartbeat_at=NULL,"
                    "wait_round=COALESCE(wait_round,0)+1 "
                    "WHERE prompt_id=? AND status=? AND worker_port=? AND claim_id IS ? "
                    "AND EXISTS (SELECT 1 FROM scheduler_workers w WHERE w.port=scheduler_jobs.worker_port "
                    "AND w.active_prompt_id=scheduler_jobs.prompt_id AND w.claim_id IS scheduler_jobs.claim_id "
                    "AND w.worker_epoch IS scheduler_jobs.worker_epoch)",
                    (WAITING, port if keep_last_port else None, prompt_id, RUNNING, port, claim_id),
                ).rowcount
                if not changed:
                    row = connection.execute(
                        'SELECT status,claim_id FROM scheduler_jobs WHERE prompt_id=?', (prompt_id,)
                    ).fetchone()
                    if row and claim_id and row["claim_id"] != claim_id:
                        raise SuspensionConflict("superseded")
                    if row and claim_id and row["status"] == WAITING:
                        raise SuspensionConflict("already_waiting")
                    if row and row["status"] in (WORKER_LOST, CANCELLED):
                        raise SuspensionConflict(row["status"])
                    raise ValueError('Cannot suspend a workflow that is not running on this worker')
                connection.execute(
                    'UPDATE scheduler_workers SET active_prompt_id=NULL,claim_id=NULL WHERE port=? AND active_prompt_id=?',
                    (port, prompt_id),
                )
                connection.execute('COMMIT')
            except Exception:
                connection.execute('ROLLBACK')
                raise

    def resume(self, prompt_id: str, expected_round: Optional[int] = None) -> bool:
        """Move a waiting prompt back to the queue, at most once per wait round.

        ``expected_round`` is the ``wait_round`` the caller judged ready. A
        check that read round N and arrives after the prompt already resumed
        and suspended again (round N+1) changes nothing.
        """
        query = 'UPDATE scheduler_jobs SET status=? WHERE prompt_id=? AND status=?'
        params: tuple = (QUEUED, prompt_id, WAITING)
        if expected_round is not None:
            query += ' AND COALESCE(wait_round,0)=?'
            params += (int(expected_round),)
        with closing(self._connect()) as connection:
            return bool(connection.execute(query, params).rowcount)

    def waiting_jobs(self) -> list[dict]:
        """Suspended prompts with the round they are waiting in."""
        with closing(self._connect()) as connection:
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT prompt_id, owner_id, COALESCE(wait_round,0) AS wait_round, disk_wait "
                    "FROM scheduler_jobs WHERE status=? ORDER BY sequence",
                    (WAITING,),
                ).fetchall()
            ]

    def running_jobs(self, owner_id: str = None, admin: bool = False) -> list[dict]:
        query = "SELECT * FROM scheduler_jobs WHERE status = ?"
        params: list = [RUNNING]
        if not admin:
            query += " AND owner_id = ?"
            params.append(owner_id or "")
        with closing(self._connect()) as connection:
            return [
                dict(row)
                for row in connection.execute(query, tuple(params)).fetchall()
            ]

    def client_ingress(self, client_id: str) -> Optional[int]:
        if not client_id:
            return None
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT ingress_port
                FROM scheduler_jobs
                WHERE client_id = ? AND ingress_port IS NOT NULL
                ORDER BY sequence DESC
                LIMIT 1
                """,
                (client_id,),
            ).fetchone()
        return int(row["ingress_port"]) if row and row["ingress_port"] else None

    def worker_ports(self, stale_seconds: int = 60) -> list[int]:
        cutoff = time.time() - max(1, int(stale_seconds))
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT port
                FROM scheduler_workers
                WHERE last_heartbeat >= ? AND quarantine_reason IS NULL
                ORDER BY port
                """,
                (cutoff,),
            ).fetchall()
        return [int(row["port"]) for row in rows]

    def idle_worker_ports(self, resource_class: str, stale_seconds: int = 60) -> list[int]:
        cutoff = time.time() - max(1, int(stale_seconds))
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT worker.port
                FROM scheduler_workers AS worker
                LEFT JOIN scheduler_jobs AS active
                  ON active.prompt_id = worker.active_prompt_id AND active.status = ?
                WHERE worker.last_heartbeat >= ? AND worker.quarantine_reason IS NULL
                  AND active.prompt_id IS NULL
                  AND (worker.resource_class = 'default' OR ? = 'default'
                       OR worker.resource_class = ?)
                ORDER BY worker.port
                """,
                (RUNNING, cutoff, resource_class, resource_class),
            ).fetchall()
        return [int(row["port"]) for row in rows]

    def upsert_asset(
        self,
        asset_id: str,
        owner_id: str,
        prompt_id: str,
        worker_port: int,
        data: dict,
    ) -> None:
        if not asset_id:
            return
        file_path = str(data.get("fullpath") or data.get("file_path") or "")
        with closing(self._connect()) as connection:
            connection.execute(
                """
                INSERT INTO scheduler_assets(
                    asset_id, owner_id, prompt_id, worker_port,
                    file_path, data, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(asset_id) DO UPDATE SET
                    owner_id = excluded.owner_id,
                    prompt_id = excluded.prompt_id,
                    worker_port = excluded.worker_port,
                    file_path = excluded.file_path,
                    data = excluded.data,
                    updated_at = excluded.updated_at
                """,
                (
                    str(asset_id),
                    owner_id or "",
                    prompt_id,
                    int(worker_port or 0),
                    file_path,
                    json.dumps(data, ensure_ascii=False, separators=(",", ":")),
                    time.time(),
                ),
            )

    def get_asset(self, asset_id: str) -> Optional[dict]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT * FROM scheduler_assets WHERE asset_id = ?", (str(asset_id),)
            ).fetchone()
        return dict(row) if row else None


class WorkerHeartbeat:
    def __init__(
        self,
        store: SchedulerStore,
        port: int,
        interval_seconds: int,
        stale_seconds: int,
        resource_class: str = "default",
    ):
        self.store = store
        self.port = int(port)
        self.interval_seconds = max(1, int(interval_seconds))
        self.stale_seconds = max(self.interval_seconds * 2, int(stale_seconds))
        self.resource_class = str(resource_class or "default")
        self.pid = os.getpid()
        self.worker_epoch = uuid.uuid4().hex
        self.registration_epoch = self.worker_epoch if os.getenv("AM_WORKER_OWNERSHIP") == "1" else None
        self.isolation_enabled = bool(self.registration_epoch and os.getenv("AM_WORKER_ISOLATE") == "1")
        self.quarantine_reason = None
        self._persisted = False
        self.started_at = time.time()
        self._lock = threading.Lock()
        self._consumer = None
        self._conflict = False
        self._phase = "unobserved"
        self._claim_digest = self._busy_at = None
        self._last_alive = self._dead_at = None
        self._sequence = 0
        self._last_success = self._last_error = None
        self._failures = 0
        self._next_warning = 0.0
        self.metrics_snapshot = self.active_writers = None
        if __package__ and os.getenv("AM_SQLITE_METRICS", "1") == "1":
            from .sqlite_metrics import active_writers, set_port, snapshot
            set_port(self.port)
            self.metrics_snapshot = snapshot
            self.active_writers = active_writers
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"account-manager-heartbeat-{self.port}",
            daemon=True,
        )

    def start(self) -> None:
        self.store.register_worker(self.port, self.pid, self.resource_class,
                                   worker_epoch=self.registration_epoch, started_at=self.started_at)
        self.quarantine_reason = self.store.quarantine_reason(self.port)
        self._persisted = bool(self.quarantine_reason)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def observe(self, phase, claim_id=None):
        thread = threading.current_thread()
        with self._lock:
            if self._consumer is None and phase == "claim":
                self._consumer = thread
            if self._consumer is not thread:
                self._conflict = True
                if self.isolation_enabled:
                    self.quarantine_reason = self.quarantine_reason or "identity_conflict"
            else:
                self._phase = phase
                self._claim_digest = hashlib.sha256(claim_id.encode()).hexdigest() if claim_id else None

    def snapshot(self):
        with self._lock:
            now = time.time()
            self._sequence += 1
            if self._conflict:
                status = "identity_conflict"
            elif self._consumer is None:
                status = "unobserved"
            elif self._consumer.is_alive():
                status = "alive"
                self._last_alive = now
            else:
                status = "dead"
                if self._dead_at is None:
                    self._dead_at = now
            if self.isolation_enabled and not self.quarantine_reason:
                if status in ("dead", "identity_conflict"):
                    self.quarantine_reason = status
                elif self._phase == "blocked":
                    self.quarantine_reason = "blocked"
            return dict(schema_version=1, port=self.port, pid=self.pid, worker_epoch=self.worker_epoch,
                        quarantine_reason=self.quarantine_reason,
                        probe_enabled=self.isolation_enabled and os.getenv("AM_WORKER_PROBE") == "1",
                        started_at=self.started_at, at=now, sequence=self._sequence, thread=status,
                        phase=self._phase, last_alive=self._last_alive, dead_at=self._dead_at,
                        heartbeat_success=self._last_success, heartbeat_error=self._last_error,
                        heartbeat_failures=self._failures, claim_digest=self._claim_digest,
                        writer_busy_at=self._busy_at if self._thread.is_alive() else None)

    def _beat(self):
        try:
            if self.isolation_enabled:
                self.snapshot()
                if self.quarantine_reason and not self._persisted:
                    self._persisted = self.store.quarantine(
                        self.port, self.pid, self.registration_epoch, self.quarantine_reason)
            self.store.heartbeat(self.port, self.pid, self.stale_seconds, self.resource_class,
                                 worker_epoch=self.registration_epoch,
                                 job_refresh_seconds=min(15, self.stale_seconds / 2))
        except Exception as error:
            code = getattr(error, "sqlite_errorname", None) or type(error).__name__
            with self._lock:
                self._failures += 1
                self._last_error = code
                self._busy_at = time.time() if is_sqlite_busy(error) else None
            if time.monotonic() >= self._next_warning:
                self._next_warning = time.monotonic() + 60
                logging.getLogger(__name__).warning("Heartbeat failed port=%s code=%s", self.port, code)
        else:
            with self._lock:
                self._last_success = time.time()
                self._failures = 0
                self._last_error = self._busy_at = None

    def _run(self) -> None:
        while not self._stop.wait(_beat_delay(self.port, self.interval_seconds, time.monotonic())):
            self._beat()
