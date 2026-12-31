"""Shared, short-lived direct API admissions. No cumulative usage quotas."""
import asyncio
import hashlib
import json
import logging
import math
import os
import shutil
import sqlite3
import stat
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from pathlib import Path

import psutil

from . import direct_diagnostics as diag

LOG = logging.getLogger(__name__)
GIB = 1024**3
MAX_BUSY = 30
IO_BUSY = 'api_disk_io_busy'
RECOVERING = 'api_recovery_pending'
# Default, minimum, maximum and admin label. All values are integers.
FIELDS = {
    'prompt_enabled': (0, 0, 1, 'POST /am/api/prompt（含管理员，1 开 / 0 关）'),
    'enabled': (1, 0, 1, '开放直连 API（1 开 / 0 关）'),
    'uploads': (1, 1, 8, '全机同时上传'),
    'per_minute': (3, 1, 60, '全机每 60 秒上传次数'),
    'heavy': (1, 1, 4, '全机同时处理素材'),
    'task_interval': (60, 60, 600, '每账号直连任务间隔（秒）'),
    'user_tasks': (1, 1, 8, '每账号直连运行上限'),
    'user_waiting': (1, 1, 16, '每账号直连排队上限'),
    'tasks': (2, 1, 8, '全机直连运行上限'),
    'waiting': (2, 1, 16, '全机直连排队上限'),
    'delivery': (10, 1, 100, '直连结果落盘 MiB/s'),
    'downloads': (2, 1, 8, '全机同时下载'),
    'user_downloads': (1, 1, 4, '每账号同时下载'),
    'speed': (5, 1, 50, '每账号下载 MiB/s'),
    'total_speed': (10, 1, 100, '全机下载 MiB/s'),
    'poll': (5, 1, 300, '状态查询间隔（秒）'),
    'history': (15, 1, 600, '列表查询间隔（秒）'),
    'queries': (5, 1, 50, '全机每秒查询次数'),
    'cpu': (40, 5, 80, 'CPU 持续超标线 ≥（%）'),
    'cpu_seconds': (3, 1, 5, 'CPU 连续超标时间（秒）'),
    'cpu_critical': (65, 5, 95, 'CPU 立即暂停 ≥（%）'),
    'memory': (12, 1, 512, '可用内存 ≤（GiB）'),
    'disk': (100, 1, 10000, '扣除预留后剩余磁盘 ≤（GiB）'),
    'busy': (MAX_BUSY, 5, MAX_BUSY, '磁盘 IO 忙碌率 ≥（%）'),
    'io_seconds': (3, 1, 5, '磁盘 IO 持续超标判定（秒）'),
    'io_critical': (60, 30, 95, '磁盘 IO 严重压力 ≥（%）'),
    'io_resume': (20, 1, 20, '持续或严重 IO 压力恢复线上限（%）'),
    'short_resume': (25, 1, 25, '短时 IO 波动恢复线上限（%）'),
    'short_recover': (2, 1, 60, '短时 IO 波动恢复观察（秒）'),
    'psi': (12, 1, 20, 'IO PSI some avg10 ≥（%）'),
    'load': (8, 1, 256, '系统 1 分钟负载 ≥'),
    'workers': (3, 0, 128, '空闲 Worker ≤（个）'),
    'running': (6, 1, 128, '网页运行数 ≥（个）'),
    'web_uploads': (5, 1, 128, '网页并发上传数 ≥（个）'),
    'queued': (3, 1, 128, '网页等待数 ≥（个）'),
    'sample_ttl': (4, 2, 30, '监控数据失效 ≥（秒）'),
    'recover': (20, 1, 600, '持续压力恢复观察（秒）'),
    'pixels': (16, 1, 34, '图片百万像素上限'),
    'isolate': (int(sys.platform == 'linux' and Path('/run/systemd/system').exists()), 0, 1, 'systemd 隔离检查（1 开 / 0 关）'),
    'cores': (2, 1, 8, '隔离检查 CPU 核数'),
    'ram': (4, 1, 16, '隔离检查内存 GiB'),
    'read': (20, 1, 100, '隔离检查读取 MiB/s'),
    'write': (10, 1, 100, '隔离检查写入 MiB/s'),
}
POOL_FIELDS = dict(FIELDS,workers=(3,0,7,'至少为网页保留的实例数'),
                   heavy=(1,1,8,'API 上传与执行合计上限'),
                   pool_users=(4,1,24,'同时有在途任务的员工数上限'),
                   isolate=(1,0,1,'独立进程检查（1 开 / 0 关）'),
                   read=(20,1,100,'检查输入读取 MiB/s'),write=(10,1,100,'检查输入及素材写入 MiB/s'))
DEFAULT = {k: v[0] for k, v in FIELDS.items()}
ERRORS = {
    'api_employee_users_full': (429, '同时有在途任务的员工人数已达上限，请稍后再试。'),
    'api_prompt_paused': (403, '直连 API 资源保护已关闭专用提交。'),
    'api_permission_denied': (403, '此账号未开通该项 API 权限，请联系管理员。'),
    'api_user_queue_full': (429, '您的直连任务已经在排队。'),
    'api_global_queue_full': (429, '全机直连任务等待队列已满。'),
    'api_user_concurrency_exceeded': (429, '您的直连任务正在运行。'),
    'api_global_concurrency_exceeded': (429, '全机直连任务运行数已达上限。'),
    'api_task_rate_limited': (429, '直连任务提交过于频繁，请按返回的秒数等待。'),
    'api_globally_disabled': (503, '管理员已暂停直连 API。'),
    'api_user_disabled': (403, '管理员已暂停您的直连 API 权限。'),
    'api_user_cooldown': (429, '连续超频，请等待冷却结束。'),
    'api_user_rate_limited': (429, '上传过于频繁，请等待账号上传间隔结束。'),
    'api_user_upload_busy': (429, '您的账号仍在上传素材。'),
    'api_global_rate_limited': (429, '全机最近 60 秒 API 上传次数已达上限。'),
    'api_global_upload_busy': (429, '全机 API 上传通道已满。'),
    'api_processing_busy': (503, '服务器素材处理通道已满。'),
    'api_user_download_limited': (429, '您的并行下载数已达上限。'),
    'api_global_download_busy': (429, '全机 API 下载通道已满。'),
    'api_user_poll_limited': (429, '查询过于频繁，请降低查询频率。'),
    'api_global_poll_limited': (429, '全机 API 查询频率已达上限。'),
    'api_web_queue_active': (503, '网页任务正在排队，优先处理网页请求。'),
    'api_web_priority': (503, '正在优先处理网页任务或上传。'),
    'api_web_capacity_reserved': (503, '剩余处理通道已留给网页。'),
    'api_cpu_busy': (503, '服务器 CPU 使用率过高。'),
    'api_system_overloaded': (503, '服务器系统负载过高。'),
    'api_memory_low': (503, '服务器可用内存不足。'),
    'api_disk_io_busy': (503, '服务器磁盘读写压力过高。'),
    'api_disk_space_low': (507, '扣除已接任务预留后磁盘余量不足。'),
    'api_disk_reservation_failed': (507, '无法为本次上传预留临时文件和保存空间。'),
    'api_resource_monitor_unavailable': (503, '资源监控或共享限流服务不可用。'),
    'api_recovery_pending': (503, '服务器仍在恢复观察期。'),
}
UNAVAILABLE = 'api_resource_monitor_unavailable'


def device(path):
    dev = os.stat(path).st_dev
    node = Path(f'/sys/dev/block/{os.major(dev)}:{os.minor(dev)}').resolve(strict=True)
    return (node.parent if (node / 'partition').exists() else node).name


class PromptDenied(Exception):
    """Final admission failed inside the scheduler transaction, before commit."""


PERMISSIONS = {'upload': 'upload', 'download': 'download', 'history': 'query',
               'poll': 'query', 'metadata': 'query', 'prompt': 'prompt'}


def permitted(user, kind):
    key = PERMISSIONS.get(kind)
    return key is None or bool(user.get(key, 1))


def web_pressure(m, c):
    if m['queued'] >= c['queued']:
        return 'api_web_queue_active', f"网页等待 {m['queued']} 个 ≥ {c['queued']} 个"
    if m['running'] >= c['running']:
        return 'api_web_priority', f"网页运行 {m['running']} 个 ≥ {c['running']} 个"
    if m['web_uploads'] >= c['web_uploads']:
        return 'api_web_priority', f"网页正在上传素材 {m['web_uploads']} 个 ≥ {c['web_uploads']} 个"
    if m['idle'] is not None and m['idle'] <= c['workers']:
        return 'api_web_capacity_reserved', f"空闲 Worker {m['idle']} 个 ≤ {c['workers']} 个"
    return None, ''


def io_limits(c):
    return [min(MAX_BUSY, c['busy']), c['io_critical'], c['io_seconds']]


def io_window(previous, busy, elapsed, c):
    """Count consecutive measured seconds independently for both thresholds."""
    limits = io_limits(c)
    if not 0 < elapsed < c['sample_ttl']:
        return None
    if not previous or previous.get('limits') != limits:
        previous = {}
    return dict(limits=limits,
                elevated=previous.get('elevated', 0) + elapsed if busy >= limits[0] else 0,
                severe=previous.get('severe', 0) + elapsed if busy >= limits[1] else 0)


def io_triggered(m, c):
    busy = m['busy']
    if busy < min(MAX_BUSY, c['busy']):
        return False
    window = m.get('io_window')
    # Old snapshots and concurrent settings changes cannot prove a short spike.
    if busy >= 85 or not window or window.get('limits') != io_limits(c):
        return True
    return (window['elevated'] >= c['io_seconds'] or
            (busy >= c['io_critical'] and window['severe'] >= 2))


def pressure(m, c):
    if diag.cpu_triggered(m,c):
        return 'api_cpu_busy'
    if m['memory'] <= c['memory']:
        return 'api_memory_low'
    if io_triggered(m, c) or m['psi'] >= c['psi']:
        return 'api_disk_io_busy'
    if m['load'] >= c['load']:
        return 'api_system_overloaded'
    if m['free'] - m['reserved'] <= c['disk']:
        return 'api_disk_space_low'


class SharedSampler:
    """One Linux sampler per local lease database. Only the lock owner publishes."""
    def __init__(self, gate, directory=Path('/dev/shm')):
        self.gate = gate
        key = hashlib.sha256(os.fsencode(gate.store.path.resolve())).hexdigest()[:24]
        self.folder = directory / f'am-pressure-{os.geteuid()}-{key}'
        self.snapshot = self.folder / 'sample.json'
        self.lock = None
        self.leader = False

    def elect(self):
        import fcntl
        if self.leader:
            return True
        if self.lock is None:
            self.folder.mkdir(mode=0o700, exist_ok=True)
            info = self.folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError('Unsafe API monitor directory')
            self.lock = (self.folder / 'leader.lock').open('ab')
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        self.leader = True
        self.gate.health['elections'] += 1
        self.snapshot.unlink(missing_ok=True)
        self.gate.recovery = {k: dict(v, since=None) for k, v in
                              self.gate.metrics.get('protection', {}).get('resources', {}).items()}
        self.gate.metrics = {}
        self.gate.previous = None
        self.gate.warmed = False
        self.gate.io_since = self.gate.io_seen = None
        self.gate.io_blocked = None
        self.gate.sampler_pid = os.getpid()
        LOG.info('Direct API sampler elected pid=%s', os.getpid())
        return True

    def close(self):
        if self.lock:
            self.lock.close()
            self.lock = None
        self.leader = False

    def publish_health(self):
        g = self.gate
        if not g.port or not self.lock or g.clock()-g.health_at<5:
            return
        g.health_at = g.clock()
        path = self.folder / f'health-{int(g.port)}.json'
        tmp = path.with_suffix(f'.{os.getpid()}.new')
        with g.store.stats_lock:
            stats = g.store.lock_stats.copy()
        stats['sources']=g.sources.snapshot(g.health_at,g.report.get('workers',[]))
        stats.update(g.health, activity=g.web_activity.snapshot(g.health_at), at=g.health_at, port=int(g.port),pid=os.getpid(),leader=self.leader)
        tmp.write_text(json.dumps(stats),encoding='ascii')
        os.replace(tmp,path)

    def tick(self):
        g = self.gate
        g.folder = self.folder
        with suppress(OSError):
            self.publish_health()
        if not self.elect():
            try:
                data = json.loads(self.snapshot.read_bytes())
            except FileNotFoundError:
                g.health['missing']+=1
                g.missing = '共享快照尚未发布或采样失败'
                g.metrics = {}
                return
            m, c = data['metrics'], {**DEFAULT, **data['config']}
            if not m or not 0 <= g.clock()-m['at'] < c['sample_ttl']:
                g.health['missing']+=1
                g.missing = '采样预热中' if not m else '共享快照已过期'
                g.metrics = {}
                return
            # Do not publish a partial or invalid sample to concurrent admissions.
            pressure(m, c)
            g.config, g.io_blocked, g.blocked = c, data['io'], data['blocked']
            g.sampler_pid, g.metrics = data['pid'], m
            g.report = data.get('report',{})
            g.health['last_ok']=m['at']
            return
        try:
            g.sample()
            data = dict(metrics=g.metrics, config=g.config, io=g.io_blocked,
                        blocked=g.blocked, pid=g.sampler_pid, report=g.report)
            tmp = self.snapshot.with_suffix('.new')
            tmp.write_text(json.dumps(data, allow_nan=False), encoding='ascii')
            os.replace(tmp, self.snapshot)
        except Exception:
            g.metrics = {}
            self.snapshot.unlink(missing_ok=True)
            raise


class ResourceGate:
    def __init__(self, store, scheduler, root):
        self.store, self.scheduler, self.root = store, scheduler, Path(root)
        self.employee_pool = False
        self.metrics = {}
        self.previous = None
        self.warmed = False
        self.io_blocked = None
        self.blocked = None
        self.recovery = {}
        self.config = DEFAULT.copy()
        self.trips = diag.Trips()
        self.sources = diag.RequestSources()
        self.web_activity = diag.WebActivity()
        self.telemetry = diag.Telemetry()
        self.report = {}
        self.folder = None
        self.monitor_dir = Path(os.getenv('AM_MONITOR_DIR', str(Path(__file__).parents[1]/'resource-monitor')))
        self.database_paths = {'leases': store.path}
        self.health_at = 0
        self.health = dict(elections=0,failures=0,missing=0,diagnostic_errors=0,last_ok=None)
        self.workers = []
        self.missing = '监控初始化中'
        self.port = None
        self.sampler_pid = None
        self.io_since = self.io_seen = self.io_marker = None
        self.io_pending = False
        self.io_tier = None
        self.io_hot_since = None
        self.last_warning = 0
        self.clock = store.clock

    def initialize(self):
        with self.store.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS direct_io_stop(id INTEGER PRIMARY KEY CHECK(id=1),
                    reason TEXT NOT NULL, healthy_since REAL, seen REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS direct_settings(owner TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS direct_calls(id TEXT PRIMARY KEY, owner TEXT, kind TEXT,
                    started REAL, expires REAL, bytes INTEGER DEFAULT 0);
                CREATE INDEX IF NOT EXISTS direct_web_counts ON direct_calls(kind,owner,started);
                CREATE INDEX IF NOT EXISTS direct_started ON direct_calls(started);
                CREATE INDEX IF NOT EXISTS direct_expires ON direct_calls(expires);
                CREATE TABLE IF NOT EXISTS direct_denials(owner TEXT, code TEXT, bucket INTEGER,
                    at REAL, count INTEGER, metrics TEXT, PRIMARY KEY(owner,code,bucket));
                CREATE TABLE IF NOT EXISTS direct_cooling(owner TEXT PRIMARY KEY, until_at REAL);
                CREATE TABLE IF NOT EXISTS direct_prompt_audit(at REAL, owner TEXT, detail TEXT);
                CREATE INDEX IF NOT EXISTS direct_prompt_time ON direct_prompt_audit(at);
                CREATE TABLE IF NOT EXISTS direct_stats(owner TEXT, kind TEXT, hits INTEGER, bytes INTEGER,
                    PRIMARY KEY(owner,kind));
            ''')

    def settings(self, db, owner=''):
        row = db.execute('SELECT value FROM direct_settings WHERE owner=?', (owner,)).fetchone()
        config = {**({} if owner else DEFAULT), **(json.loads(row[0]) if row else {})}
        if not owner:
            # Saved values from earlier releases must never relax the ceiling.
            config['busy'] = min(MAX_BUSY, config['busy'])
            if self.employee_pool:
                config.setdefault('pool_users',POOL_FIELDS['pool_users'][0])
            else:
                config['heavy'] = min(FIELDS['heavy'][2],config['heavy'])
        return config

    def prompt_enabled(self):
        with self.store.connect() as db:
            return self.settings(db)['prompt_enabled'] == 1

    def shared_io(self, db):
        row = db.execute('SELECT reason FROM direct_io_stop WHERE id=1').fetchone()
        if row and self.sampler_pid and self.io_blocked == RECOVERING:
            return RECOVERING
        return row[0] if row else None

    @staticmethod
    def io_row(db):
        return db.execute('SELECT seen FROM direct_io_stop WHERE id=1').fetchone()

    def io_duration(self, busy, c, now, marker, window=None):
        # The first elevated sample covers the preceding measurement interval.
        # Lost continuity cannot prove a spike was short. Never downgrade a trip.
        continuous = self.io_seen is not None and 0 <= now-self.io_seen < c['sample_ttl']
        if marker is None:
            self.io_tier = 'short' if busy >= c['busy'] and not self.io_pending else 'uncertain'
            self.io_since = self.io_hot_since = None
        elif not continuous or marker != self.io_marker or self.io_tier is None:
            self.io_tier = 'uncertain'
            self.io_since = self.io_hot_since = None
        if busy >= c['busy']:
            if self.io_hot_since is None:
                self.io_hot_since = now - window['elevated'] if window else (self.io_seen if continuous else now)
            if busy >= c['io_critical']:
                self.io_tier = 'critical'
            elif self.io_tier == 'short' and (window['elevated'] if window else now-self.io_hot_since) >= c['io_seconds']:
                self.io_tier = 'sustained'
        else:
            self.io_hot_since = None
        self.io_seen = now
        return min(c['short_recover'],c['recover']) if self.io_tier=='short' else c['recover']

    def sampled_io(self, busy, c, now, row, window=None):
        # The durable row is the stop latch, including during a rolling upgrade.
        # Keep the countdown in the elected process. A takeover restarts it.
        hot = io_triggered(dict(busy=busy, io_window=window), c)
        if not hot and not row and not self.io_pending:
            self.io_seen = now
            self.io_marker = self.io_since = self.io_tier = self.io_hot_since = None
            return None
        required = self.io_duration(busy, c, now, row[0] if row else None, window)
        if hot:
            self.io_pending = True
            self.io_since = None
        if self.io_pending and not row:
            with self.store.connect(True) as db:
                db.execute('INSERT OR IGNORE INTO direct_io_stop VALUES(1,?,NULL,?)', (IO_BUSY, now))
            row = (now,)
        self.io_pending = False
        self.io_marker = row[0]
        if hot or busy >= diag.io_line(c, self.io_tier):
            self.io_since = None
            return IO_BUSY
        if self.io_since is None:
            self.io_since = now
        if now-self.io_since < required:
            return RECOVERING
        with self.store.connect(True) as db:
            # Never clear a newer trip from another version of the service.
            if not db.execute('DELETE FROM direct_io_stop WHERE id=1 AND seen=?', (self.io_marker,)).rowcount:
                return IO_BUSY
        self.io_since = None
        return None

    def observe_io(self, busy, c, now, window=None):
        # Serialize changes only during a trip. Healthy sampling does no writes.
        hot = io_triggered(dict(busy=busy, io_window=window), c)
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM direct_io_stop WHERE id=1').fetchone()
            if not hot and not row:
                self.io_seen = now
                self.io_marker = self.io_since = self.io_tier = self.io_hot_since = None
                return None
            if row and row['reason'] == IO_BUSY and busy < c['io_critical'] and 0 <= now-row['seen'] < 1:
                return IO_BUSY
        with self.store.connect(True) as db:
            row = db.execute('SELECT * FROM direct_io_stop WHERE id=1').fetchone()
            if not hot and not row:
                return None
            if row and now < row['seen'] and not hot:
                return row['reason']
            required = self.io_duration(busy, c, now, row['seen'] if row else None, window)
            if hot or busy >= diag.io_line(c, self.io_tier):
                reason, since = IO_BUSY, None
            else:
                reason = RECOVERING
                since = row['healthy_since']
                if since is None or not 0 <= now-row['seen'] < c['sample_ttl']:
                    since = now
                if now-since >= required:
                    db.execute('DELETE FROM direct_io_stop WHERE id=1')
                    return None
            if not row or row['reason'] != reason or row['healthy_since'] != since or now-row['seen'] >= 1:
                db.execute('INSERT OR REPLACE INTO direct_io_stop VALUES(1,?,?,?)', (reason, since, now))
                self.io_marker = now
            self.io_since = since
            return reason

    def transfer_stop(self, config=None):
        c = config or self.config
        m = self.metrics
        if not m or not 0 <= self.clock()-m['at'] < c['sample_ttl']:
            return UNAVAILABLE
        if io_triggered(m, c) or m['psi'] >= c['psi']:
            return IO_BUSY
        return self.io_blocked

    def configure(self, actor, owner, changes, clear=False):
        allowed = {'enabled': (1, 0, 1), 'interval': (60, 60, 86400), 'web_max': (0, 0, 600),
                   **{name: (1, 0, 1) for name in PERMISSIONS.values()}} if owner else (POOL_FIELDS if self.employee_pool else FIELDS)
        if not isinstance(changes, dict):
            raise ValueError('config')
        for k, v in changes.items():
            if k not in allowed or type(v) is not int or not allowed[k][1] <= v <= allowed[k][2]:
                raise ValueError(k)
        with self.store.connect(True) as db:
            if clear and owner:
                db.execute('DELETE FROM direct_cooling WHERE owner=?', (owner,))
                db.execute('DELETE FROM direct_denials WHERE owner=? AND at>?', (owner, self.clock()-60))
            if changes:
                value = {**self.settings(db, owner), **changes}
                db.execute('INSERT OR REPLACE INTO direct_settings VALUES(?,?)', (owner, json.dumps(value)))
            self.store.event(db, actor, owner, None, 'direct_clear' if clear else 'direct_config', changes)

    def queue_reader(self):
        db = sqlite3.connect(self.scheduler.database, timeout=.2)
        if self.employee_pool:
            # Read-only projection local to the policy connection. Never add pool jobs to
            # main.scheduler_direct: pre-upgrade dispatchers cannot claim such markers.
            db.execute("CREATE TEMP VIEW scheduler_direct AS SELECT prompt_id FROM main.scheduler_jobs "
                       "WHERE ingress_port=443 AND request_source='api' AND status IN ('running','waiting','queued')")
        db.execute('BEGIN')
        return db

    def queue(self, *, sample=False):
        if not self.scheduler:
            return dict(queued=0, running=0, idle=None, reserved=0)
        with closing(self.queue_reader()) as db:
            if sample:
                self.workers = diag.workers(db,self.clock())
            counts = dict(db.execute("SELECT status,count(*) FROM scheduler_jobs WHERE NOT EXISTS (SELECT 1 FROM scheduler_direct d WHERE d.prompt_id=scheduler_jobs.prompt_id) AND status IN ('running','queued') GROUP BY status"))
            processing = db.execute("SELECT count(*) FROM scheduler_jobs JOIN scheduler_direct USING(prompt_id) "
                                    "WHERE status='running'").fetchone()[0]
            draining = (' AND NOT EXISTS (SELECT 1 FROM scheduler_draining_workers d WHERE d.port=w.port)'
                        if self.employee_pool else '')
            idle = db.execute('SELECT count(*) FROM scheduler_workers w WHERE active_prompt_id IS NULL '
                              'AND last_heartbeat>? AND quarantine_reason IS NULL'+draining,
                              (self.clock()-(10 if self.employee_pool else 60),)).fetchone()[0]
            reserved = (db.execute('SELECT coalesce(sum(remaining),0) FROM scheduler_disk_reservations').fetchone()[0]
                        if self.scheduler.disk_budget or self.employee_pool else 0)
        return dict(queued=counts.get('queued', 0), running=counts.get('running', 0), idle=idle, processing=processing, reserved=reserved/GIB)

    def resource_recovery(self, m, c):
        # Only a resource which actually tripped must pass its own recovery line.
        # Disk busy has its own shared latch, separate from free space and IO PSI.
        now = m['at']
        continuous = 0 <= now - self.metrics.get('at', now) < c['sample_ttl']
        values = dict(m, disk=m['free'] - m['reserved'])
        hits = {hit[0]: hit for hit in diag.conditions(m, c, now)}
        for key in ('cpu', 'memory', 'disk', 'psi', 'load'):
            if key not in hits and key not in self.recovery:
                continue
            state = self.recovery.setdefault(key, dict(first=now, since=None))
            target = c[key] * {'cpu': .8, 'psi': .75}.get(key, 1)
            state.update(target=round(target, 3), required=c['recover'])
            if key in hits:
                state.update(last=now, hits=[hits[key]])
            if key in hits or (key in ('cpu', 'psi') and values[key] >= target):
                state.update(since=None, reset=now)
            elif not continuous or state['since'] is None:
                state['since'] = now
            elif now - state['since'] >= c['recover']:
                del self.recovery[key]
        return pressure({**m, 'busy': 0}, c) or (RECOVERING if self.recovery else None)

    def cpu_window(self, m, c):
        previous = self.metrics
        elapsed = m['at']-previous.get('at',m['at'])
        seconds = 0
        if m['cpu'] >= c['cpu'] and 0 < elapsed < c['sample_ttl']:
            seconds = elapsed
            if previous.get('cpu_limit') == c['cpu']:
                seconds += previous.get('cpu_elapsed',0)
        m.update(cpu_limit=c['cpu'],cpu_elapsed=seconds)

    def sample(self):
        started = time.monotonic()
        now = self.clock()
        with self.store.connect() as db:
            c = self.settings(db)
            row = self.io_row(db) if self.sampler_pid else None
        busy = psi = 0
        window = None
        if sys.platform == 'linux':
            name = device(self.root)
            disk = psutil.disk_io_counters(perdisk=True)[name]
            lines = Path('/proc/pressure/io').read_text().splitlines()
            psi = float(lines[0].split()[1].split('=')[1])
            tick = time.monotonic()
            if self.previous:
                elapsed = tick-self.previous[0]
                delta = disk.busy_time-self.previous[1]
                busy = 100 if delta < 0 or not 0 < elapsed < c['sample_ttl'] else min(100, delta/(elapsed*10))
                window = io_window(self.metrics.get('io_window'), busy, elapsed, c)
            self.previous = (tick, disk.busy_time)
        # Publish before scheduler queries so a busy scheduler cannot hide a disk trip.
        if self.warmed or busy >= c['busy']:
            self.io_blocked = (self.sampled_io(busy, c, now, row, window) if self.sampler_pid
                               else self.observe_io(busy, c, now, window))
        m = dict(at=now, io_window=window, cpu=psutil.cpu_percent(), memory=psutil.virtual_memory().available/GIB,
                 load=os.getloadavg()[0] if hasattr(os, 'getloadavg') else 0, busy=busy, psi=psi,
                 free=shutil.disk_usage(self.root).free/GIB, **self.queue(sample=True))
        if window:
            window['observing'] = busy >= c['busy'] and not self.io_blocked and not io_triggered(m, c)
        self.cpu_window(m,c)
        if self.io_blocked:
            m.update(io_tier=self.io_tier,io_elapsed=now-self.io_hot_since if self.io_hot_since is not None else 0)
        reason = self.resource_recovery(m, c)
        if self.warmed and sys.platform == 'linux':
            try:
                m['device'] = name
                self.telemetry.history(m,c)
                weighted = None
                with suppress(OSError,ValueError,IndexError):
                    weighted = int(Path(f'/sys/class/block/{name}/stat').read_text().split()[10])
                self.telemetry.io(m,disk,tick,lines,weighted)
                self.report = self.telemetry.report(now,self.workers)
                m['process_at'] = self.report['process_at']
                m['top_io'] = self.report['top'][:3]
            except Exception:
                # Optional diagnostics must never make admission fail or authorize traffic.
                self.health['diagnostic_errors']+=1
        m['sample_ms'] = round((time.monotonic()-started)*1000,2)
        m['protection'] = self.trips.capture(m,c,self.io_blocked,self.io_since,self.recovery)
        m['sampler'] = self.sampler_pid or os.getpid()
        m['sampler_port'] = self.port
        state = self.io_blocked or reason
        if state != getattr(self, '_logged_state', None):
            LOG.warning('Direct API resource state: %s', state or 'ready')
            self._logged_state = state
        self.config, self.blocked = c, reason
        if self.warmed:
            self.metrics = m
            self.health['last_ok']=now
        self.warmed = True

    async def lifecycle(self, app):
        executor = ThreadPoolExecutor(1, thread_name_prefix="api-pressure")
        sampler = SharedSampler(self) if sys.platform == 'linux' else None
        async def monitor():
            ready = False
            while True:
                try:
                    if not ready:
                        await asyncio.to_thread(self.initialize)
                        ready = True
                    await asyncio.get_running_loop().run_in_executor(executor, sampler.tick if sampler else self.sample)
                except Exception as exc:
                    self.health['failures']+=1
                    self.missing = '采样异常 '+type(exc).__name__
                    self.metrics = {}
                    if self.clock()-self.last_warning > 60:
                        LOG.exception('Direct API monitor unavailable')
                        self.last_warning = self.clock()
                await asyncio.sleep(.25 if sampler and not sampler.leader else 1)
        task = asyncio.create_task(monitor())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            # Queue release after any in-flight sample, even on cancellation.
            if sampler:
                await asyncio.get_running_loop().run_in_executor(executor, sampler.close)
            executor.shutdown(wait=False)

    def emergency(self):
        m = self.metrics
        return bool(m and self.clock()-m['at'] < 8 and (m['cpu'] >= 80 or m['memory'] < 6
                    or m['busy'] >= 85 or m['psi'] >= 20 or m['free'] < min(60, self.config['disk'])))

    def check(self, c, kind, active, evidence=None):
        m = self.metrics
        if stop := self.transfer_stop(c):
            return stop
        if self.blocked:
            return self.blocked
        live = {**m, **self.queue(), 'free': shutil.disk_usage(self.root).free/GIB}
        live['web_uploads'] = sum(r['kind']=='web' for r in active)
        if evidence is not None:
            evidence.update(live)
        if self.employee_pool and live['queued'] and kind in ('prompt','upload','probe'):
            return 'api_web_queue_active'
        if reason := pressure(live, c) or web_pressure(live, c)[0]:
            return reason
        uploads = sum(r['kind'] == 'upload' for r in active) + int(kind == 'upload')
        if kind in ('upload', 'probe') and live.get('processing', 0) and uploads+live['processing'] > c['heavy']:
            return 'api_processing_busy'
        reserve = 9 if self.employee_pool and kind=='prompt' else 0
        # Pool audio can reach 256 MiB. Budget input, probe and final copy.
        if live['free'] - live['reserved'] - uploads*(.75 if self.employee_pool else 48/1024) - reserve <= c['disk']:
            return 'api_disk_reservation_failed'
        if live['memory'] - uploads*(c['ram'] if c['isolate'] else .5) <= c['memory']:
            return 'api_memory_low'

    def recheck(self, owner):
        # An upload may spend two minutes receiving data. Recheck before opening codecs.
        with self.store.connect() as db:
            c = self.settings(db)
            if not c['enabled']:
                return 'api_globally_disabled'
            user = self.settings(db, owner)
            if not user.get('enabled', 1):
                return 'api_user_disabled'
            if not permitted(user, 'upload'):
                return 'api_permission_denied'
            if stop := self.shared_io(db):
                return stop
            active = db.execute('SELECT kind FROM direct_calls WHERE expires>?', (self.clock(),)).fetchall()
        return self.check(c, 'probe', active)

    def interrupted(self, owner, code, context, kind='upload'):
        with self.store.connect(True) as db:
            diag.record(db,owner,code,self.clock(),self.metrics,self.settings(db),
                        dict(context,kind=kind,phase='入队复查' if kind == 'prompt' else '接收或检查'),self.missing,None)

    def admit(self, owner, kind, context=None, *, pending=()):
        if self.employee_pool and kind=='upload':
            with self.scheduler.admission_lock(timeout=1) as locked:
                if not locked:
                    self.interrupted(owner,'api_processing_busy',context or {})
                    return dict(error='api_processing_busy',delay=2)
                return self._admit(owner,kind,context,pending)
        return self._admit(owner,kind,context,pending)

    def _admit(self, owner, kind, context, pending):
        with self.store.connect(True) as db:
            now = self.clock()
            c, user = self.settings(db), self.settings(db, owner)
            evidence = dict(self.metrics)
            request = dict(context or {},kind=kind,phase='准入')
            def deny(code, delay=30):
                bucket = int(now//60)
                diag.record(db,owner,code,now,evidence,c,request,self.missing,math.ceil(delay))
                if code in ('api_user_rate_limited', 'api_user_poll_limited', 'api_user_upload_busy', 'api_user_download_limited', 'api_user_cooldown'):
                    n = db.execute("SELECT sum(count) FROM direct_denials WHERE owner=? AND bucket=? AND code LIKE 'api_user_%'",
                                   (owner, bucket)).fetchone()[0]
                    if n >= 5 and (code != 'api_user_cooldown' or n in (20, 50)):
                        delay = 7200 if n >= 50 else 1800 if n >= 20 else 300
                        LOG.warning('Direct API account cooldown owner=%s seconds=%s', owner, delay)
                        db.execute('INSERT OR REPLACE INTO direct_cooling VALUES(?,?)', (owner, now+delay))
                        code = 'api_user_cooldown'
                return dict(error=code, delay=math.ceil(delay))
            if not c['enabled']:
                return deny('api_globally_disabled', 0)
            if not user.get('enabled', 1):
                return deny('api_user_disabled', 0)
            if not permitted(user, kind):
                return deny('api_permission_denied', 0)
            if self.employee_pool and kind == 'prompt' and not c['prompt_enabled']:
                return deny('api_prompt_paused', 0)
            if kind == 'prompt' and not self.scheduler:
                return deny(UNAVAILABLE)
            cool = db.execute('SELECT until_at FROM direct_cooling WHERE owner=?', (owner,)).fetchone()
            if cool and cool[0] > now:
                return deny('api_user_cooldown', cool[0]-now)
            if kind not in ('poll','metadata') and (stop := self.shared_io(db) or self.transfer_stop(c)):
                return deny(stop, 120)
            db.execute('DELETE FROM direct_calls WHERE started<=? AND expires<=?', (now-600, now))
            active = db.execute('SELECT * FROM direct_calls WHERE expires>?', (now,)).fetchall()
            if kind in ('download', 'task', 'prompt', 'history'):
                if reason := self.check(c, kind, active, evidence):
                    return deny(reason, 120)
            if kind in ('upload', 'download'):
                same = [r for r in active if r['kind'] == kind]
                own = sum(r['owner'] == owner for r in same)
            if kind == 'upload':
                cfg = self.store._config(db)
                interval = max(60, cfg['api_upload_interval_seconds'], user.get('interval', 0))
                request['interval'] = interval
                if own >= cfg['api_upload_max_concurrent']:
                    return deny('api_user_upload_busy', 5)
                if len(same) >= c['uploads']:
                    return deny('api_global_upload_busy')
                if len(same) >= c['heavy']:
                    return deny('api_processing_busy')
                previous = db.execute("SELECT last_started FROM api_uploads WHERE user_id=?", (owner,)).fetchone()
                if previous and previous[0]+interval > now:
                    return deny('api_user_rate_limited', previous[0]+interval-now)
                starts = db.execute("SELECT started FROM direct_calls WHERE kind='upload' AND started>? ORDER BY started", (now-60,)).fetchall()
                if len(starts) >= c['per_minute']:
                    return deny('api_global_rate_limited', starts[-c['per_minute']][0]+60-now)
                # Only budget a second probe if a channel is actually available.
                if reason := self.check(c, kind, active, evidence):
                    return deny(reason, 120)
                if self.employee_pool:
                    self.scheduler.mark_pool_upload()
                db.execute('INSERT OR REPLACE INTO api_uploads VALUES(?,?,1)', (owner, now))
                c['limits'] = self.store.media_limits(cfg)
            elif kind in ('task', 'prompt'):
                last = db.execute("SELECT max(started) FROM direct_calls WHERE owner=? AND kind IN ('task','prompt')", (owner,)).fetchone()[0]
                if last is not None and last+c['task_interval'] > now:
                    request.update(interval=c['task_interval'],elapsed=round(now-last,3))
                    return deny('api_task_rate_limited', last+c['task_interval']-now)
                if kind == 'prompt':
                    with closing(self.queue_reader()) as queue:
                        if reason := self.queue_limit(queue, owner, c, pending, pool=self.employee_pool):
                            return deny(reason)
            elif kind == 'download':
                if own >= c['user_downloads']:
                    return deny('api_user_download_limited', 10)
                if len(same) >= c['downloads']:
                    return deny('api_global_download_busy', 10)
            else:
                # Node lookup, identity and recovery calls use the global query bucket, but
                # must not make the SDK's immediate follow-up status lookup a cooldown hit.
                last = None if kind=='metadata' else db.execute('SELECT max(started) FROM direct_calls WHERE owner=? AND kind=? AND started>?',
                                  (owner, kind, now-c[kind])).fetchone()[0]
                if last is not None:
                    request.update(interval=c[kind],elapsed=round(now-last,3))
                    return deny('api_user_poll_limited', last+c[kind]-now)
                if db.execute("SELECT count(*) FROM direct_calls WHERE kind IN ('poll','history','metadata') AND started>?", (now-1,)).fetchone()[0] >= c['queries']:
                    return deny('api_global_poll_limited', 1)
            key = uuid.uuid4().hex
            db.execute('INSERT INTO direct_calls VALUES(?,?,?,?,?,0)', (key, owner, kind, now, now+180))
            grant = dict(key=key, config=c)
            if self.employee_pool:
                grant['upload_interval'] = max(60,self.store._config(db)['api_upload_interval_seconds'],user.get('interval',0))
                grant['permissions'] = {k:bool(user.get(k,1)) for k in ('upload','download','prompt','query')}
            return grant

    @staticmethod
    def queue_limit(db, owner, c, pending=(), *, pool=False):
        total, own = db.execute("SELECT count(*),coalesce(sum(owner_id=?),0) FROM scheduler_jobs "
                                "JOIN scheduler_direct USING(prompt_id) WHERE status='queued'", (owner,)).fetchone()
        owners = set()
        if pool:
            owners.update(row[0] for row in db.execute('SELECT DISTINCT owner_id FROM scheduler_jobs '
                          'JOIN scheduler_direct USING(prompt_id)'))
        # A gateway handoff may be durable before the dispatcher has acknowledged it.
        for job, user in pending:
            if not db.execute('SELECT 1 FROM scheduler_jobs WHERE prompt_id=?', (job,)).fetchone():
                total += 1
                own += int(user == owner)
                owners.add(user)
        if pool:
            if owner not in owners and len(owners)>=c['pool_users']:
                return 'api_employee_users_full'
            # External waits release a worker, never the global in-flight budget.
            active = db.execute("SELECT count(*) FROM scheduler_jobs JOIN scheduler_direct USING(prompt_id) "
                                "WHERE status IN ('running','waiting')").fetchone()[0]
            if total + active >= c['waiting'] + c['tasks']:
                return 'api_global_queue_full'
        if own >= c['user_waiting']:
            return 'api_user_queue_full'
        if total >= c['waiting']:
            return 'api_global_queue_full'

    def reserve_prompt(self, db, owner, prompt_id):
        # The scheduler writer serializes racing submissions from different ports.
        # Never acquire the lease database writer while holding this transaction.
        with self.store.connect() as state:
            c, user = self.settings(state), self.settings(state, owner)
            if not c['enabled']:
                raise PromptDenied('api_globally_disabled')
            if not user.get('enabled', 1) or not permitted(user, 'prompt'):
                raise PromptDenied('api_permission_denied')
            if stop := self.shared_io(state):
                raise PromptDenied(stop)
            active = state.execute('SELECT kind FROM direct_calls WHERE expires>?', (self.clock(),)).fetchall()
        if reason := self.check(c, 'prompt', active) or self.queue_limit(db, owner, c):
            raise PromptDenied(reason)
        db.execute('INSERT INTO scheduler_direct VALUES(?)', (prompt_id,))

    def can_claim(self, db, owner):
        # Called in the scheduler write transaction. Do not open a second writer.
        try:
            with self.store.connect() as state:
                c = self.settings(state)
                if (not c['enabled'] or self.transfer_stop(c) or self.blocked or self.shared_io(state)
                        or pressure(self.metrics,c)
                        or not self.settings(state, owner).get('enabled', 1)):
                    return False
                uploads = state.execute("SELECT kind FROM direct_calls WHERE kind IN ('upload','web') AND expires>?",
                                        (self.clock(),)).fetchall()
        except (OSError, sqlite3.Error, ValueError):
            return False
        if self.scheduler and self.scheduler.disk_budget:
            reserved = db.execute('SELECT coalesce(sum(remaining),0) FROM scheduler_disk_reservations').fetchone()[0]
            if shutil.disk_usage(self.root).free-reserved <= c['disk']*GIB:
                return False
        from .scheduler_store import direct_capacity
        web_uploads = sum(row[0]=='web' for row in uploads)
        return direct_capacity(db, owner, c, self.clock(), len(uploads)-web_uploads, web_uploads)

    def web(self, owner):
        key = f"{self.port or 0}:{uuid.uuid4().hex}"
        # A separate, admin opt-in account policy. Never consult the direct resource gate here.
        with self.store.connect(True) as db:
            now = self.clock()
            db.execute("DELETE FROM direct_calls WHERE kind='web' AND started<=? AND expires<=?",(now-60,now))
            limit = self.settings(db,owner).get('web_max',0)
            if limit:
                last = db.execute("SELECT started FROM direct_calls WHERE kind='web' AND owner=? AND started>? "
                                  'ORDER BY started DESC LIMIT 1 OFFSET ?', (owner,now-60,limit-1)).fetchone()
                if last:
                    return max(1,math.ceil(last[0]+60-now))
            db.execute('INSERT INTO direct_calls VALUES(?,?,?,?,?,0)', (key, owner, 'web', now, now+180))
        return key

    def renew(self, key, *, upload=False):
        if upload and self.employee_pool:
            with self.scheduler.admission_lock(timeout=1) as locked:
                if not locked:
                    return 0
                return self._renew(key,True)
        return self._renew(key,False)

    def _renew(self,key,mark):
        with self.store.connect(True) as db:
            now = self.clock()
            if mark:
                self.scheduler.mark_pool_upload()
            return db.execute('UPDATE direct_calls SET expires=? WHERE id=? AND expires>?', (now+180, key, now)).rowcount

    def audit_prompt(self, owner, entry):
        now = self.clock()
        with self.store.connect(True) as db:
            db.execute('INSERT INTO direct_prompt_audit VALUES(?,?,?)', (now, owner, json.dumps(entry)))
            db.execute('DELETE FROM direct_prompt_audit WHERE at<?', (now-7*86400,))
            db.execute('DELETE FROM direct_prompt_audit WHERE rowid <= '
                       '(SELECT rowid FROM direct_prompt_audit ORDER BY rowid DESC LIMIT 1 OFFSET 1999) - 1')

    def finish(self, key, size):
        with self.store.connect(True) as db:
            db.execute('INSERT INTO direct_stats SELECT owner,kind,1,? FROM direct_calls WHERE id=? AND kind<>? '
                       'ON CONFLICT(owner,kind) DO UPDATE SET hits=hits+1, bytes=bytes+excluded.bytes', (size,key,'web'))
            db.execute('DELETE FROM direct_calls WHERE id=? AND kind=?', (key,'download'))
            db.execute('UPDATE direct_calls SET expires=0,bytes=? WHERE id=?', (size,key))

    def instance_sources(self):
        now=self.clock()
        fresh=0<=now-self.metrics.get('at',0)<self.config['sample_ttl']
        return diag.instance_sources(self.folder,self.report if fresh else {},now)

    def overview(self):
        now = self.clock()
        with self.store.connect() as db:
            config = self.settings(db)
            shared = self.shared_io(db)
            accounts = {u: json.loads(v) for u,v in db.execute("SELECT * FROM direct_settings WHERE owner<>''")}
            active = [dict(row) for row in db.execute(
                "SELECT kind,owner,started,CASE WHEN kind='web' AND instr(id,':')>0 "
                "THEN CAST(id AS INTEGER) END AS port FROM direct_calls WHERE expires>?", (now,))]
            web_usage = [dict(r) for r in db.execute(
                "SELECT owner,sum(started>?) AS recent,sum(expires>?) AS active FROM direct_calls "
                "WHERE kind='web' AND (started>? OR expires>?) GROUP BY owner ORDER BY recent DESC LIMIT 200",
                (now-60,now,now-60,now))]
            cooling = dict(db.execute('SELECT * FROM direct_cooling WHERE until_at>?', (now,)))
            stats = [dict(row) for row in db.execute('SELECT * FROM direct_stats')]
            prompts = [dict(json.loads(detail), at=at, owner=uid) for at,uid,detail in db.execute(
                'SELECT at,owner,detail FROM direct_prompt_audit WHERE at>=? ORDER BY at DESC LIMIT 60', (now-7*86400,))]
            denials = [dict(r) for r in db.execute('SELECT * FROM direct_denials ORDER BY at DESC LIMIT 60')]
        for row in denials:
            row['message'] = ERRORS.get(row['code'], (None, row['code']))[1]
            row['metrics'] = json.loads(row['metrics'])
        web = [r for r in active if r['kind']=='web']
        m = dict(self.metrics, web_uploads=len(web)) if self.metrics else {}
        message = ''
        reason = shared or self.transfer_stop(config) or self.blocked
        if not reason:
            reason = pressure(m,config)
        if not config['enabled']:
            reason = 'api_globally_disabled'
        elif not reason:
            reason, message = web_pressure(m, config)
            if self.employee_pool and m['queued']:
                reason,message = 'api_web_queue_active','网页任务排队中，员工 API 新任务让行'
            if reason == 'api_web_priority' and m['running'] < config['running']:
                oldest = min(web, key=lambda r:r['started'])
                message += f" · 最早上传 {oldest['port'] or '未知端口'} · 已持续 {max(0,int(now-oldest['started']))} 秒"
        if self.scheduler:
            with closing(self.queue_reader()) as db:
                active.extend(dict(kind=status, owner=uid) for uid,status in db.execute(
                    "SELECT owner_id,status FROM scheduler_jobs JOIN scheduler_direct USING(prompt_id) "
                    "WHERE status IN ('running','queued')"))
        health=diag.health_files(self.folder,now)
        if not any(h['port']==self.port for h in health):
            activity=diag.web_activity(health+[dict(activity=self.web_activity.snapshot(now))])
        else:
            activity=diag.web_activity(health)
        writers = diag.writer_report(self.monitor_dir, now, self.database_paths)
        fields = POOL_FIELDS if self.employee_pool else FIELDS
        return dict(employee_pool=self.employee_pool,prompts=prompts,writers=writers,web_activity=activity,web_usage=web_usage,report=self.report,health=health,server_at=now,
                    hits=diag.conditions(m,config,now), missing=self.missing if not m else '',
                    sampler_pid=self.sampler_pid, config=config, fields=fields, accounts=accounts, metrics=m, active=active,
                    warning=message or (ERRORS[reason][1] if reason else ''), cooling=cooling, stats=stats, denials=denials)
