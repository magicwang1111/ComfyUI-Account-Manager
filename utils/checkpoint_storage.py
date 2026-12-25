"""Shared disk reservations and reference-checked checkpoint collection."""

import hashlib
import json
import logging
import shutil
import sqlite3
import threading
import time
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

from filelock import FileLock, Timeout

GIB = 1024 ** 3
LOG = logging.getLogger(__name__)
DISK_WAIT = '磁盘空间不足，等待释放空间（保留 10 GiB）。'
LOCK_WAIT_SECONDS = 300


def _busy(error):
    return isinstance(error, sqlite3.OperationalError) and (
        getattr(error, 'sqlite_errorcode', 0) & 255
    ) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class CheckpointStorage:
    def __init__(self, scheduler, root, agent_database, history_database, output_dir,
                 *, reserve_bytes=10 * GIB, job_bytes=GIB, delivery_bytes=GIB):
        self.scheduler = scheduler
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.agent_database = str(agent_database)
        self.history_database = str(history_database)
        self.output_dir = Path(output_dir).resolve()
        self.reserve_bytes = max(10 * GIB, int(reserve_bytes))
        self.delivery_bytes = max(1, int(delivery_bytes))
        self.job_bytes = max(self.delivery_bytes, int(job_bytes))
        self.wake = threading.Event()
        self.stop_event = threading.Event()
        self.collection_lock = FileLock(scheduler.database + '.checkpoint-gc.lock', timeout=0)
        with closing(scheduler._connect()) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS scheduler_delivery_pace(id INTEGER PRIMARY KEY, next_at REAL);
                CREATE TABLE IF NOT EXISTS scheduler_disk_reservations (
                    prompt_id TEXT PRIMARY KEY, remaining INTEGER NOT NULL,
                    inflight INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS scheduler_checkpoint_gc (
                    prompt_id TEXT PRIMARY KEY, reason TEXT NOT NULL,
                    reclaimed_bytes INTEGER NOT NULL DEFAULT 0, checked_at REAL NOT NULL);
            ''')
            scheduler._ensure_column(db, 'scheduler_disk_reservations', 'inflight', 'INTEGER NOT NULL DEFAULT 0')
            scheduler._ensure_column(db, 'scheduler_disk_reservations', 'write_kind', 'TEXT')
            # Adopt work that predates the rollout before allowing new claims.
            db.execute("INSERT OR IGNORE INTO scheduler_disk_reservations(prompt_id,remaining) SELECT prompt_id,? "
                       "FROM scheduler_jobs WHERE status IN ('running','waiting')", (self.job_bytes,))

    def reserve(self, db, prompt_id, minimum=None):
        """Called inside the scheduler's BEGIN IMMEDIATE, including job claim."""
        old = db.execute('SELECT remaining FROM scheduler_disk_reservations WHERE prompt_id=?',
                         (prompt_id,)).fetchone()
        remaining = old[0] if old else 0
        minimum = (max(remaining, self.delivery_bytes) if old else self.job_bytes) if minimum is None else int(minimum)
        extra = max(0, minimum - remaining)
        total = db.execute('SELECT COALESCE(SUM(remaining),0) FROM scheduler_disk_reservations').fetchone()[0]
        free = shutil.disk_usage(self.root).free
        if free - total - extra < self.reserve_bytes:
            db.execute('UPDATE scheduler_jobs SET disk_wait=? WHERE prompt_id=?', (DISK_WAIT, prompt_id))
            return False
        db.execute('INSERT INTO scheduler_disk_reservations(prompt_id,remaining) VALUES (?,?) '
                   'ON CONFLICT(prompt_id) DO UPDATE SET remaining=excluded.remaining',
                   (prompt_id, remaining + extra))
        db.execute('UPDATE scheduler_jobs SET disk_wait=NULL WHERE prompt_id=?', (prompt_id,))
        return True

    def admit(self, db, prompt_id):
        row = db.execute('SELECT remaining FROM scheduler_disk_reservations WHERE prompt_id=?',
                         (prompt_id,)).fetchone()
        if row and shutil.disk_usage(self.root).free - row[0] >= self.reserve_bytes:
            # Existing delivery keeps its allocation when new work is blocked.
            return True
        return self.reserve(db, prompt_id)

    @contextmanager
    def _budget_transaction(self):
        # Retry only lock acquisition, never a node, file write or paid request.
        with closing(self.scheduler._connect()) as db:
            db.execute(f'PRAGMA busy_timeout={min(250, self.scheduler.busy_timeout_ms)}')
            deadline = time.monotonic() + LOCK_WAIT_SECONDS
            warned = False
            while True:
                try:
                    db.execute('BEGIN IMMEDIATE')
                    break
                except sqlite3.OperationalError as error:
                    if not _busy(error):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError('磁盘预算数据库持续繁忙，检查点已保留；未自动重跑节点或付费请求。') from error
                    if not warned:
                        LOG.warning('Disk budget waiting for SQLite writer; execution will retry the reservation only')
                        warned = True
                    time.sleep(0.1)
            try:
                yield db
                db.execute('COMMIT')
            finally:
                if db.in_transaction:
                    db.execute('ROLLBACK')

    def before_submit(self, prompt_id):
        with self._budget_transaction() as db:
            return self.reserve(db, prompt_id, self.delivery_bytes)

    def before_write(self, prompt_id, size, *, delivery=False):
        pause = 0
        with self._budget_transaction() as db:
            # Delivery already paid for can use its reservation even when new
            # admissions are blocked. Only growth needs additional free space.
            row = db.execute('SELECT remaining FROM scheduler_disk_reservations WHERE prompt_id=?',
                             (prompt_id,)).fetchone()
            minimum = int(size) + (0 if delivery else self.delivery_bytes)
            available = shutil.disk_usage(self.root).free
            inflight = db.execute('SELECT COALESCE(SUM(inflight),0) FROM scheduler_disk_reservations '
                                  'WHERE prompt_id<>?', (prompt_id,)).fetchone()[0]
            room = available - inflight - size >= self.reserve_bytes
            ok = bool(row and row[0] >= int(size) and room)
            if not ok:
                ok = room and self.reserve(db, prompt_id, minimum)
            if ok:
                db.execute('UPDATE scheduler_disk_reservations SET inflight=?,write_kind=? WHERE prompt_id=?',
                           (int(size), '视频交付' if delivery else '检查点', prompt_id))
            gate = getattr(self.scheduler, 'resource_gate', None)
            if ok and delivery and size > 0 and gate:
                direct = db.execute('SELECT 1 FROM scheduler_direct WHERE prompt_id=?', (prompt_id,)).fetchone()
                if direct or gate.emergency():
                    now = time.time()
                    rate = gate.config['delivery'] * 1024**2
                    if gate.emergency() or gate.blocked or gate.transfer_stop():
                        rate = min(rate, 2*1024**2)
                    row = db.execute('SELECT next_at FROM scheduler_delivery_pace WHERE id=1').fetchone()
                    start = max(now, min(now+30, row[0])) if row else now
                    end = start + size/rate
                    db.execute('INSERT OR REPLACE INTO scheduler_delivery_pace VALUES(1,?)', (end,))
                    pause = end-now
        if pause:
            # Never hold a SQLite writer while waiting for the next delivery chunk.
            time.sleep(pause)
        if not ok:
            raise OSError(DISK_WAIT + ' 检查点未覆盖；请勿重新提交已付费任务。')

    def written(self, prompt_id, net_bytes):
        with self._budget_transaction() as db:
            db.execute('UPDATE scheduler_disk_reservations SET remaining=MAX(0,remaining-?),inflight=0,write_kind=NULL '
                       'WHERE prompt_id=?', (int(net_bytes), prompt_id))

    def _connect_collection(self):
        db = self.scheduler._connect()
        try:
            db.execute('ATTACH DATABASE ? AS agents', (self.agent_database,))
            db.execute('ATTACH DATABASE ? AS histories', (self.history_database,))
            return db
        except Exception:
            db.close()
            raise

    def _delivery_reason(self, db, prompt_id):
        row = db.execute('SELECT data FROM histories.history WHERE prompt_id=?', (prompt_id,)).fetchone()
        if not row:
            return 'history_missing'
        item = json.loads(row[0])
        if (item.get('status') or {}).get('status_str') != 'success':
            return 'history_not_success'
        outputs = item.get('outputs')
        if not isinstance(outputs, dict):
            return 'delivery_unconfirmed'

        def verify(value):
            if isinstance(value, dict):
                if value.get('filename'):
                    # Input previews describe source media, not the delivered
                    # result. Collection never touches the input directory.
                    if value.get('type') == 'input':
                        return True
                    if value.get('type') != 'output':
                        return False
                    path = (self.output_dir / value.get('subfolder', '') / value['filename']).resolve()
                    if not path.is_relative_to(self.output_dir) or not path.is_file():
                        return False
                for key in ('file_path', 'fullpath'):
                    if value.get(key):
                        path = Path(value[key]).resolve()
                        if not path.is_relative_to(self.output_dir) or not path.is_file():
                            return False
                return all(verify(child) for child in value.values())
            if isinstance(value, list):
                return all(verify(child) for child in value)
            return True

        return '' if verify(outputs) else 'output_missing_or_temporary'

    def _reason(self, db, prompt_id, now):
        job = db.execute('SELECT status,finished_at FROM scheduler_jobs WHERE prompt_id=?', (prompt_id,)).fetchone()
        if not job:
            return 'unknown_owner'
        if job['status'] not in ('completed', 'cancelled', 'failed'):
            return 'job_' + job['status']
        if db.execute("SELECT 1 FROM histories.sqlite_master WHERE type='table' AND name='pending_history'").fetchone():
            if db.execute("SELECT 1 FROM histories.pending_history WHERE prompt_id=? LIMIT 1", (prompt_id,)).fetchone():
                return 'pending_history'
        if db.execute('SELECT 1 FROM scheduler_workers WHERE active_prompt_id=?', (prompt_id,)).fetchone():
            return 'worker_reference'
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'scheduler_cloud_calls' in tables and db.execute(
                "SELECT 1 FROM scheduler_cloud_calls WHERE prompt_id=? "
                "AND state NOT IN ('succeeded','failed','cancelled')", (prompt_id,)).fetchone():
            return 'cloud_reference'
        if 'scheduler_api_recovery' in tables and db.execute(
                "SELECT 1 FROM scheduler_api_recovery WHERE prompt_id=? AND state='pending'",
                (prompt_id,)).fetchone():
            return 'recovery_reference'
        if db.execute("SELECT 1 FROM agents.agent_tasks WHERE json_extract(job,'$.workflow_prompt_id')=? "
                      "AND state NOT IN ('completed','failed','cancelled')", (prompt_id,)).fetchone():
            return 'agent_reference'
        if db.execute("SELECT 1 FROM agents.agent_tasks t CROSS JOIN agents.agent_children c ON t.id=c.task_id "
                      "LEFT JOIN scheduler_jobs j ON j.prompt_id=c.prompt_id "
                      "WHERE json_extract(t.job,'$.workflow_prompt_id')=? "
                      "AND (j.status IS NULL OR j.status NOT IN ('completed','failed','cancelled'))",
                      (prompt_id,)).fetchone():
            return 'child_reference'
        if job['status'] == 'completed':
            return self._delivery_reason(db, prompt_id)
        if job['status'] == 'failed' and (not job['finished_at'] or now - job['finished_at'] < 86400):
            return 'failed_retention_24h'
        return ''

    def collect_one(self, prompt_id, *, dry_run=False):
        directory = self.root / hashlib.sha256(prompt_id.encode()).hexdigest()
        reclaimed = 0
        now = time.time()
        detached = None
        with closing(self._connect_collection()) as db:
            db.execute('PRAGMA busy_timeout=0')
            try:
                # Retained checkpoints never need a writer except to release failed budgets.
                db.execute('BEGIN')
                reason = self._reason(db, prompt_id, now)
                db.execute('COMMIT')
                files = []
                if directory.is_symlink() or directory.resolve().parent != self.root:
                    reason = 'unsafe_directory'
                elif directory.exists():
                    files = list(directory.iterdir())
                    if any(p.is_symlink() or not p.is_file() or p.suffix not in ('.pt', '.json', '.tmp')
                           for p in files):
                        reason = 'unknown_file'
                size = sum(p.stat().st_size for p in files if p.is_file() and not p.is_symlink())
                if dry_run or reason not in ('', 'failed_retention_24h'):
                    return dict(prompt_id=prompt_id, reason=reason or 'eligible', bytes=size, reclaimed=0)
                # Recheck ownership under all three writer locks. Only detach a
                # verified directory. A crash leaves unknown directories retained.
                db.execute('BEGIN IMMEDIATE')
                reason = self._reason(db, prompt_id, time.time())
                if reason not in ('', 'failed_retention_24h'):
                    return dict(prompt_id=prompt_id, reason=reason, bytes=size, reclaimed=0)
                if not reason and (files or directory.exists() or directory.is_symlink()):
                    if (directory.is_symlink() or directory.resolve().parent != self.root or
                            set(directory.iterdir()) != set(files) or
                            any(p.is_symlink() or not p.is_file() for p in files)):
                        return dict(prompt_id=prompt_id, reason='directory_changed', bytes=size, reclaimed=0)
                    target = self.root / ('.gc-' + uuid.uuid4().hex)
                    directory.rename(target)
                    detached = target
                db.execute('DELETE FROM scheduler_disk_reservations WHERE prompt_id=?', (prompt_id,))
                db.execute('INSERT INTO scheduler_checkpoint_gc VALUES (?,?,?,?) '
                           'ON CONFLICT(prompt_id) DO UPDATE SET reason=excluded.reason, '
                           'reclaimed_bytes=reclaimed_bytes+excluded.reclaimed_bytes, checked_at=excluded.checked_at',
                           (prompt_id, reason or 'collected', size if detached else 0, now))
                db.execute('COMMIT')
            except sqlite3.OperationalError as error:
                if _busy(error):
                    return dict(prompt_id=prompt_id, reason='database_busy', bytes=0, reclaimed=0)
                raise
            finally:
                if db.in_transaction:
                    try:
                        if detached is not None:
                            detached.rename(directory)
                    finally:
                        db.execute('ROLLBACK')
        if detached is not None:
            for path in files:
                (detached / path.name).unlink()
            detached.rmdir()
            reclaimed = size
        return dict(prompt_id=prompt_id, reason=reason or 'eligible', bytes=size, reclaimed=reclaimed)

    def sweep(self, *, dry_run=False):
        with closing(self.scheduler._connect()) as db:
            ids = [r[0] for r in db.execute('SELECT prompt_id FROM scheduler_jobs')]
            reserved = {r[0] for r in db.execute('SELECT prompt_id FROM scheduler_disk_reservations')}
        owners = {hashlib.sha256(p.encode()).hexdigest(): p for p in ids}
        candidates = set(reserved)
        report = []
        for directory in self.root.iterdir():
            prompt_id = owners.get(directory.name)
            if prompt_id:
                candidates.add(prompt_id)
            else:
                size = 0
                if directory.is_dir() and not directory.is_symlink():
                    size = sum(p.stat().st_size for p in directory.iterdir() if p.is_file() and not p.is_symlink())
                report.append(dict(directory=directory.name, reason='unknown_owner', bytes=size, reclaimed=0))
        for prompt_id in sorted(candidates):
            try:
                report.append(self.collect_one(prompt_id, dry_run=dry_run))
            except (OSError, ValueError) as error:
                LOG.warning('Checkpoint collection deferred for %s: %s', prompt_id, error)
                report.append(dict(prompt_id=prompt_id, reason='collection_error', bytes=0, reclaimed=0))
        return report

    def notify(self):
        self.wake.set()

    def _scheduled_sweep(self, notified):
        # The file lock serializes both the sweep and its completion stamp.
        stamp = Path(self.scheduler.database + '.checkpoint-gc.last')
        with self.collection_lock:
            try:
                age = time.time() - stamp.stat().st_mtime
            except FileNotFoundError:
                age = float('inf')
            if 0 <= age < (60 if notified else 600):
                return None
            report = self.sweep()
            stamp.touch()
            return report

    def start(self):
        def run():
            while not self.stop_event.is_set():
                notified = self.wake.is_set()
                self.wake.clear()
                try:
                    report = self._scheduled_sweep(notified)
                    if report is None:
                        self.wake.wait(60)
                        continue
                    reclaimed = sum(row['reclaimed'] for row in report)
                    retained = sum(row['bytes'] - row['reclaimed'] for row in report)
                    LOG.info('Checkpoint disk: free=%.3f GiB retained=%.3f GiB reclaimed=%.3f GiB reasons=%s',
                             shutil.disk_usage(self.root).free / GIB, retained / GIB, reclaimed / GIB,
                             dict(Counter(row['reason'] for row in report)))
                except Timeout:
                    pass
                except Exception:
                    LOG.exception('Checkpoint sweep failed; will retry')
                self.wake.wait(60)
        threading.Thread(target=run, name='checkpoint-gc', daemon=True).start()

    def stop(self):
        self.stop_event.set()
        self.wake.set()
