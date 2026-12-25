"""Shared authorization state. Never use diagnostic snapshots to grant access."""
import hashlib
import json
import math
import os
import sqlite3
import sys
import time
import uuid
import threading
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock, Timeout


MAX_API_VIDEO_MB = 15
DEFAULTS = {
    'port_limit_enabled': True, 'port_limit_mode': 'observe',
    'default_max_active_ports': 1, 'frontend_ports': [8180, 8181, 8182, 8183],
    'port_lease_ttl_seconds': 300, 'port_heartbeat_interval_seconds': 60,
    'api_upload_interval_seconds': 60, 'api_upload_max_concurrent': 1,
    'api_upload_image_mb': 3, 'api_upload_video_mb': MAX_API_VIDEO_MB,
    'upload_monitor_enabled': True, 'upload_min_bytes': 5_000_000,
    'upload_slow_bytes_per_second': 1_000_000, 'upload_slow_seconds': 15,
    'upload_stall_seconds': 15, 'upload_retention_days': 7,
    'upload_keep_curves': True, 'upload_alerts_enabled': True,
}


def validate_config(data):
    if not isinstance(data, dict) or set(data) - DEFAULTS.keys():
        raise ValueError('未知配置字段')
    value = {**DEFAULTS, **data}
    for key in ('port_limit_enabled', 'upload_monitor_enabled', 'upload_keep_curves', 'upload_alerts_enabled'):
        if type(value[key]) is not bool: raise ValueError(key)
    if value['port_limit_mode'] not in ('observe', 'enforce'): raise ValueError('port_limit_mode')
    ports = value['frontend_ports']
    if (not isinstance(ports, list) or not 1 <= len(ports) <= 64
            or any(type(p) is not int or not 1 <= p <= 65535 for p in ports)
            or len(set(ports)) != len(ports)): raise ValueError('frontend_ports')
    ranges = {'api_upload_interval_seconds': (1, 86400), 'api_upload_max_concurrent': (1, 16),
              'api_upload_image_mb': (1, 5), 'api_upload_video_mb': (1, MAX_API_VIDEO_MB),
              'default_max_active_ports': (0, 64), 'port_lease_ttl_seconds': (30, 86400),
              'port_heartbeat_interval_seconds': (10, 3600), 'upload_min_bytes': (1, 10**12),
              'upload_slow_bytes_per_second': (1, 10**10), 'upload_slow_seconds': (1, 3600),
              'upload_stall_seconds': (1, 3600), 'upload_retention_days': (1, 90)}
    for key, (low, high) in ranges.items():
        if type(value[key]) is not int or not low <= value[key] <= high: raise ValueError(key)
    if value['port_lease_ttl_seconds'] < 3 * value['port_heartbeat_interval_seconds']:
        raise ValueError('租约超时应至少为心跳间隔的三倍')
    return value


class PortLeases:
    def __init__(self, path, defaults=None, clock=time.time):
        self.path, self.clock = Path(path), clock
        self.defaults = validate_config(defaults or {})
        self.lock_stats = dict(writes=0,slow=0,locked=0,wait_ms=0,max_ms=0)
        self.stats_lock = threading.Lock()

    @contextmanager
    def connect(self, write=False):
        factory = sqlite3.Connection
        if __package__ and os.getenv('AM_SQLITE_METRICS', '1') == '1':
            from .sqlite_metrics import TimedConnection
            factory = TimedConnection
        db = sqlite3.connect(self.path, timeout=.5, factory=factory)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA busy_timeout=500')
            if write:
                if factory is not sqlite3.Connection:
                    # Skip contextlib.__enter__. Only static code names, never request data.
                    caller = sys._getframe(2)
                    db.metric_name = 'port_leases.' + caller.f_code.co_name
                    del caller
                started=time.monotonic()
                try:
                    db.execute('BEGIN IMMEDIATE')
                finally:
                    elapsed=round(1000*(time.monotonic()-started),3)
                    with self.stats_lock:
                        stats=self.lock_stats
                        stats['writes']+=1
                        stats['slow']+=int(elapsed>=10)
                        stats['wait_ms']+=elapsed
                        stats['max_ms']=max(stats['max_ms'],elapsed)
            yield db
            if write: db.commit()
        except sqlite3.OperationalError as exc:
            if 'locked' in str(exc).lower() or 'busy' in str(exc).lower():
                with self.stats_lock:
                    self.lock_stats['locked']+=1
            raise
        finally:
            db.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS quotas (user_id TEXT PRIMARY KEY, max_active_ports INTEGER);
                CREATE TABLE IF NOT EXISTS leases (
                    user_id TEXT NOT NULL, port INTEGER NOT NULL, lease_id TEXT NOT NULL,
                    generation INTEGER NOT NULL, acquired_at REAL NOT NULL, last_seen_at REAL NOT NULL,
                    expires_at REAL NOT NULL, release_reason TEXT, last_switch_at REAL,
                    PRIMARY KEY(user_id,port));
                CREATE INDEX IF NOT EXISTS leases_expiry ON leases(expires_at);
                CREATE TABLE IF NOT EXISTS audit (id INTEGER PRIMARY KEY, at REAL NOT NULL,
                    actor TEXT, user_id TEXT, port INTEGER, action TEXT NOT NULL, detail TEXT);
                CREATE INDEX IF NOT EXISTS audit_time ON audit(at);
                CREATE TABLE IF NOT EXISTS api_uploads (
                    user_id TEXT PRIMARY KEY, last_started REAL NOT NULL, slots INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS bridge_nonces (nonce TEXT PRIMARY KEY, at REAL NOT NULL);
            ''')
            db.execute('BEGIN IMMEDIATE')
            if 'next_allowed' in {r[1] for r in db.execute('PRAGMA table_info(api_uploads)')}:
                db.execute('ALTER TABLE api_uploads RENAME COLUMN next_allowed TO last_started')
                db.execute('UPDATE api_uploads SET last_started=last_started-60')
                db.execute('ALTER TABLE api_uploads ADD COLUMN slots INTEGER NOT NULL DEFAULT 1')
            db.commit()

    def media_limits(self, config=None):
        config = config or self.config()
        return {'image': min(config['api_upload_image_mb'], 5) * 1024**2,
                'video': min(config['api_upload_video_mb'], MAX_API_VIDEO_MB) * 1024**2}

    def reserve_api_upload(self, user_id):
        digest = hashlib.sha256(str(user_id).encode()).hexdigest()
        with self.connect(True) as db:
            config = self._config(db)
            limit = config['api_upload_max_concurrent']
            now = self.clock()
            row = db.execute('SELECT last_started, slots FROM api_uploads WHERE user_id=?', (user_id,)).fetchone()
            if row:
                remaining = row[0] + config['api_upload_interval_seconds'] - now
                if remaining > 0:
                    return None, math.ceil(remaining), None

            # Previous high slots may still be busy after an administrator lowers the cap.
            # BEGIN IMMEDIATE serializes admissions, but transfers hold only an OS lock.
            def slot_lock(index):
                suffix = f'-{index}' if index else ''
                return FileLock(f'{self.path}.upload-{digest}{suffix}.lock', timeout=0, thread_local=False)

            busy = 0
            slots = row[1] if row else 0
            free = slots
            highest = -1
            for index in reversed(range(slots)):
                try:
                    with slot_lock(index):
                        free = index
                except Timeout:
                    highest = max(highest, index)
                    busy += 1
                    if busy >= limit:
                        return None, 0, None
            slots = max(highest, free) + 1
            db.execute('INSERT OR REPLACE INTO api_uploads VALUES (?, ?, ?)', (user_id, now, slots))
            limits = self.media_limits(config)
            lock = slot_lock(free)
            lock.acquire()
            return lock, 0, limits

    def _config(self, db):
        row = db.execute('SELECT value FROM settings WHERE id=1').fetchone()
        config = {**self.defaults, **json.loads(row[0])} if row else dict(self.defaults)
        # Earlier versions allowed much larger files. Keep old saved settings editable.
        if config['api_upload_image_mb'] > 5:
            config['api_upload_image_mb'] = 3
        return config

    def consume_bridge_nonce(self, nonce):
        with self.connect(True) as db:
            db.execute('DELETE FROM bridge_nonces WHERE at<?',(self.clock()-60,))
            if db.execute('SELECT count(*) FROM bridge_nonces').fetchone()[0]>=10000:
                raise ValueError('bridge_capacity')
            try: db.execute('INSERT INTO bridge_nonces VALUES (?,?)',(nonce,self.clock()))
            except sqlite3.IntegrityError: raise ValueError('bridge_replay')

    def config(self):
        with self.connect() as db: return self._config(db)

    def event(self, db, actor, user, port, action, detail=None):
        # Repeated passive refusals are coalesced; configuration changes are never coalesced.
        if action in ('denied', 'would_deny', 'expired') and db.execute(
            'SELECT 1 FROM audit WHERE user_id=? AND port=? AND action=? AND at>? LIMIT 1',
            (user, port, action, self.clock()-60)).fetchone(): return
        db.execute('INSERT INTO audit(at,actor,user_id,port,action,detail) VALUES(?,?,?,?,?,?)',
                   (self.clock(), actor, user, port, action, json.dumps(detail, ensure_ascii=False)))
        db.execute('DELETE FROM audit WHERE id <= (SELECT COALESCE(MAX(id),0)-10000 FROM audit)')

    def configure(self, changes, actor):
        with self.connect(True) as db:
            config = validate_config({**self._config(db), **changes})
            db.execute('INSERT OR REPLACE INTO settings VALUES(1,?)', (json.dumps(config),))
            self.event(db, actor, None, None, 'configure', changes)
            return config

    def quota(self, user, maximum, actor):
        if maximum is not None and (type(maximum) is not int or not 0 <= maximum <= 64):
            raise ValueError('max_active_ports')
        with self.connect(True) as db:
            db.execute('INSERT OR REPLACE INTO quotas VALUES(?,?)', (user, maximum))
            self.event(db, actor, user, None, 'quota', maximum)

    def _status(self, db, user, port, admin):
        config = self._config(db)
        quota = db.execute('SELECT max_active_ports FROM quotas WHERE user_id=?', (user,)).fetchone()
        maximum = quota[0] if quota and quota[0] is not None else config['default_max_active_ports']
        if admin or not config['port_limit_enabled']: maximum = 0
        active = [dict(r) for r in db.execute(
            'SELECT * FROM leases WHERE user_id=? AND release_reason IS NULL AND expires_at>? ORDER BY port',
            (user, self.clock())) if r['port'] in config['frontend_ports']]
        return config, {'max_active_ports': maximum, 'active_ports': [r['port'] for r in active],
                        'leases': active, 'requested_port': port, 'can_switch': True,
                        'mode': config['port_limit_mode'], 'over_limit': bool(maximum and len(active)>maximum),
                        'enabled': config['port_limit_enabled'], 'managed': port in config['frontend_ports'],
                        'lease_ttl_seconds': config['port_lease_ttl_seconds'],
                        'heartbeat_interval_seconds': config['port_heartbeat_interval_seconds']}

    def status(self, user, port, admin=False):
        with self.connect() as db: return self._status(db, user, port, admin)[1]

    def check(self, user, port, admin=False, renew=True, explicit=False, release=()):
        # Use a consistent read snapshot for repeated browser requests. Never cache
        # authorization across requests or upgrade a stale read transaction.
        if not explicit and not release:
            with self.connect() as db:
                db.execute('BEGIN')
                config, result = self._status(db, user, port, admin)
                if not result['managed'] or not result['enabled']:
                    return {**result, 'allowed': True}
                live = next((r for r in result['leases'] if r['port'] == port), None)
                now = self.clock()
                if live and live['expires_at'] > now and (not renew or
                        now-live['last_seen_at'] < min(15, config['port_heartbeat_interval_seconds']/2)):
                    return {**result, 'allowed': True, 'would_deny': None}
        # Recheck quota, revocation and expiry after acquiring the writer lock.
        with self.connect(True) as db:
            now = self.clock()
            config, result = self._status(db, user, port, admin)
            if port not in config['frontend_ports'] or not config['port_limit_enabled']:
                return {**result, 'allowed': True}
            old = db.execute('SELECT * FROM leases WHERE user_id=? AND port=?', (user, port)).fetchone()
            live = old and not old['release_reason'] and old['expires_at'] > now
            remaining = set(result['active_ports']) - set(release)
            maximum = result['max_active_ports']
            code = None
            if not admin and not live and old and not explicit: code = 'PORT_LEASE_RELEASED'
            if not live and maximum and len(remaining) >= maximum and port not in remaining:
                code = 'ACTIVE_PORT_LIMIT_REACHED'
            if code:
                self.event(db, user, user, port, 'would_deny' if config['port_limit_mode']=='observe' else 'denied', code)
                if config['port_limit_mode'] == 'enforce':
                    return {**result, 'allowed': False, 'error': code}
            if explicit:
                for previous in release:
                    if previous != port: self._release(db, user, previous, user, 'switch')
            if not live:
                generation = old['generation']+1 if old else 1
                db.execute('INSERT OR REPLACE INTO leases VALUES(?,?,?,?,?,?,?,?,?)',
                           (user, port, uuid.uuid4().hex, generation, now, now,
                            now+config['port_lease_ttl_seconds'], None, now if explicit else None))
                self.event(db, user, user, port, 'switch' if explicit else 'acquired')
            elif renew and now-old['last_seen_at'] >= min(15, config['port_heartbeat_interval_seconds']/2):
                db.execute('UPDATE leases SET last_seen_at=?,expires_at=? WHERE user_id=? AND port=?',
                           (now, now+config['port_lease_ttl_seconds'], user, port))
            result = self._status(db, user, port, admin)[1]
            return {**result, 'allowed': True, 'would_deny': code}

    def _release(self, db, user, port, actor, reason):
        changed = db.execute('UPDATE leases SET expires_at=0,release_reason=?,generation=generation+1 WHERE user_id=? AND port=? AND release_reason IS NULL',
                             (reason, user, port)).rowcount
        if changed: self.event(db, actor, user, port, 'released', reason)

    def release(self, user, port, actor, reason='manual'):
        with self.connect(True) as db: self._release(db, user, port, actor, reason)

    def cleanup(self, actor):
        with self.connect(True) as db:
            # Keep tombstones: passive reconnect must not reclaim expired/released ports.
            count = db.execute("UPDATE leases SET release_reason='expired' WHERE expires_at<=? AND release_reason IS NULL",
                               (self.clock(),)).rowcount
            self.event(db, actor, None, None, 'cleanup', count)
            return count

    def overview(self):
        with self.connect() as db:
            return {'config': self._config(db), 'quotas': dict(db.execute('SELECT * FROM quotas')),
                    'leases': [dict(r) for r in db.execute('SELECT * FROM leases WHERE expires_at>? AND release_reason IS NULL', (self.clock(),))],
                    'events': [dict(r) for r in db.execute('SELECT * FROM audit ORDER BY id DESC LIMIT 200')]}
