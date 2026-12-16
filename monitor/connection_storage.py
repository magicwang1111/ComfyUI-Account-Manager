"""Bounded independent telemetry storage; all calls run outside the event loop."""
import json
import base64
import os
from pathlib import Path
import sqlite3
import threading
import time
import zlib
from contextlib import closing


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_suffix(f'.{os.getpid()}.tmp')
    try:
        with open(temp, 'w', encoding='utf-8') as handle:
            os.chmod(temp, 0o600)
            json.dump(data, handle, ensure_ascii=False)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class LoopPulse:
    """Sample aiohttp progress independently of HTTP traffic and worker activity."""
    def __init__(self):
        self.last = None
        self.recent = None
        self.handle = None

    def beat(self, loop):
        import time
        now = time.monotonic()
        if self.last is not None and now - self.last >= 2:
            self.recent = (now, now - self.last - 1)
        self.last = now
        self.handle = loop.call_later(1, self.beat, loop)

    async def start(self, app):
        import asyncio
        self.beat(asyncio.get_running_loop())

    async def stop(self, app):
        if self.handle:
            self.handle.cancel()
        self.last = self.recent = None

    def snapshot(self):
        import time
        last, recent = self.last, self.recent
        if last is None:
            return {}
        now = time.monotonic()
        data = {"loop_age_ms": max(0, int((now - last) * 1000))}
        if recent and now - recent[0] <= 60:
            data["recent_loop_delay_ms"] = int(recent[1] * 1000)
        return data


def start_worker_observer(worker, root, interval=5, pulse=None):
    """Keep thread evidence independent of HTTP sampling and SQLite waits."""
    import logging
    import time

    try:
        ticks = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
        lifecycle = f"{os.getpid()}:{ticks}"
    except (OSError, IndexError, UnicodeError):
        lifecycle = None

    def sample():
        path = root / f"worker-{worker.port}.json"
        next_warning = 0
        while True:
            try:
                sample_data = dict(worker.snapshot(), lifecycle=lifecycle)
                if pulse is not None:
                    sample_data.update(pulse.snapshot())
                if worker.metrics_snapshot:
                    sample_data["sqlite"] = worker.metrics_snapshot()
                atomic_json(path, sample_data)
            except OSError as error:
                if time.monotonic() >= next_warning:
                    next_warning = time.monotonic() + 60
                    logging.getLogger(__name__).warning("Worker snapshot failed port=%s errno=%s",
                                                        worker.port, error.errno)
            if worker._stop.wait(interval):
                return

    thread = threading.Thread(target=sample, daemon=True, name=f"worker-observer-{worker.port}")
    thread.start()
    return thread


class MonitorStorage:
    def __init__(self, root, port, retention_days=7, max_bytes=32 * 1024 * 1024):
        self.root = Path(root).resolve()
        self.port = port
        self.retention = retention_days * 86400
        self.max_bytes = max_bytes
        self._diagnostic_lock = threading.RLock()

    def write(self, snapshot, events):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self.prune_diagnostics()
        atomic_json(self.root / f'instance-{self.port}.json', snapshot)
        day = time.strftime('%Y%m%d', time.gmtime())
        log = self.root / f'events-{self.port}-{day}.jsonl'
        if log.exists() and log.stat().st_size >= self.max_bytes // 2:
            os.replace(log, log.with_suffix('.jsonl.1'))
        if events:
            with open(log, 'a', encoding='utf-8') as handle:
                os.chmod(log, 0o600)
                for event in events: handle.write(json.dumps(event, ensure_ascii=False) + '\n')
        files = sorted(self.root.glob(f'events-{self.port}-*.jsonl*'), key=lambda p: p.stat().st_mtime)
        total = sum(p.stat().st_size for p in files)
        for path in files:
            size = path.stat().st_size
            if path.stat().st_mtime < time.time() - self.retention or total > self.max_bytes:
                path.unlink()
                total -= size
        path = self.root / f'history-{self.port}.sqlite3'
        with closing(sqlite3.connect(path, timeout=1)) as db, db:
            os.chmod(path, 0o600)
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('PRAGMA max_page_count=16384')  # 64 MiB with SQLite's default 4 KiB pages
            db.execute('CREATE TABLE IF NOT EXISTS samples (at REAL PRIMARY KEY, lifecycle TEXT, data TEXT)')
            summary = {k: snapshot.get(k) for k in ('at', 'instance_port', 'pid', 'lifecycle', 'counts', 'alerts', 'resource_summary', 'http_summary', 'peaks')}
            http = snapshot.get('http')
            if http:
                # Reuse this DB. Compress bounded cumulative route counters; never store live
                # endpoint/connection details in minute history. Old rows remain readable.
                route_history = {'routes':http['routes'], 'user_routes':http['user_routes'], 'route_families':http.get('route_families')}
                summary['http_routes_zlib'] = base64.b64encode(zlib.compress(
                    json.dumps(route_history, ensure_ascii=False).encode(), 3)).decode('ascii')
            minute = int(snapshot['at'] // 60) * 60
            db.execute('INSERT OR REPLACE INTO samples VALUES (?,?,?)',
                       (minute, snapshot.get('lifecycle'), json.dumps(summary)))
            db.execute('DELETE FROM samples WHERE at < ?', (snapshot['at'] - self.retention,))
            # At most 10080 minute samples by default; freed SQLite pages are reused.
            db.execute('DELETE FROM samples WHERE at IN (SELECT at FROM samples ORDER BY at DESC LIMIT -1 OFFSET ?)',
                       (max(1, int(self.retention / 60)),))

    def current(self, stale_seconds=180):
        rows = []
        for port in range(8180, 8188):
            path = self.root / f'instance-{port}.json'
            try:
                if path.stat().st_size > 16 * 1024 * 1024: raise ValueError('oversize snapshot')
                row = json.loads(path.read_text(encoding='utf-8'))
                if not isinstance(row, dict) or row.get('instance_port') != port: raise ValueError('invalid snapshot')
                row['stale'] = time.time() - row['at'] > max(stale_seconds, row.get('sample_interval', 60) * 3)
                light_path = self.root / f'http-light-{port}.json'
                try:
                    if light_path.stat().st_size <= 16384:
                        light = json.loads(light_path.read_text(encoding='utf-8'))
                        if light['lifecycle'] == row.get('http', {}).get('process_lifecycle_id') and time.time()-light['peaks']['at'] < 15:
                            row['peaks'] = light['peaks']
                except (OSError, ValueError, KeyError, TypeError, AttributeError): pass
                incidents = self.root / f'http-incidents-{port}.json'
                try:
                    if incidents.stat().st_size <= 65536: row['http_incidents'] = json.loads(incidents.read_text(encoding='utf-8'))
                except (OSError, ValueError): pass
            except (OSError, ValueError, KeyError):
                row = {'instance_port': port, 'stale': True, 'status': 'unknown'}
            row['instance_type'] = 'frontend' if port <= 8183 else 'internal'
            rows.append(row)
        return rows

    def light(self, lifecycle, peaks):
        atomic_json(self.root / f'http-light-{self.port}.json', {'lifecycle':lifecycle, 'peaks':peaks})

    def history(self, hours=1, port=None):
        rows = []
        route_budget = 8 * 1024 * 1024
        # Bucket in SQL before deserializing. A seven-day query stays bounded.
        bucket = max(60, int(hours * 3600 / 420))
        for number in ([port] if port else range(8180, 8188)):
            path = self.root / f'history-{number}.sqlite3'
            if not path.exists(): continue
            try:
                with closing(sqlite3.connect(f'{path.as_uri()}?mode=ro', uri=True, timeout=1)) as db:
                    selected = 'SELECT MAX(at) FROM samples WHERE at >= ? GROUP BY CAST(at / ? AS INTEGER)'
                    parameters = (time.time() - hours * 3600, bucket)
                    endpoints = {at for pair in db.execute('SELECT MIN(at), MAX(at) FROM samples WHERE at IN (' +
                        selected + ') GROUP BY lifecycle', parameters) for at in pair}
                    result = db.execute('SELECT at, data FROM samples WHERE at IN (' + selected + ') ORDER BY at', parameters)
                    for record in result:
                        row = json.loads(record[1])
                        packed = row.pop('http_routes_zlib', None)
                        if packed and record[0] in endpoints:
                            # Trends only need light counters. Decode route counters at each
                            # lifecycle's two endpoints, with one total budget across all ports.
                            limit = min(route_budget, 4 * 1024 * 1024)
                            if not limit or len(packed) > 6 * 1024 * 1024:
                                row['http_routes_truncated'] = True
                                rows.append(row)
                                continue
                            decoder = zlib.decompressobj()
                            raw = decoder.decompress(base64.b64decode(packed), limit + 1)
                            if decoder.eof and len(raw) <= limit:
                                route_budget -= len(raw)
                                row['http_routes'] = json.loads(raw)
                            else: row['http_routes_truncated'] = True
                        rows.append(row)
            except (sqlite3.Error, ValueError, zlib.error):
                continue
        return rows

    def diagnostic(self, evidence):
        """Independent bounded files survive a history DB failure. Called off event loop."""
        with self._diagnostic_lock:
            path = self.root / f'http-diagnostic-{self.port}-{int(evidence["at"])}.json'
            atomic_json(path, evidence)
            index = self.root / f'http-incidents-{self.port}.json'
            try:
                recent = json.loads(index.read_text(encoding='utf-8')) if index.stat().st_size <= 65536 else []
            except (OSError, ValueError): recent = []
            recent = [r for r in recent if r['at'] >= time.time()-self.retention][-7:]
            recent.append({k:evidence.get(k) for k in ('at','signals','fd_total','diagnostic_only')})
            atomic_json(index, recent)
            self.prune_diagnostics()

    def prune_diagnostics(self):
        with self._diagnostic_lock:
            paths = sorted(self.root.glob(f'http-diagnostic-{self.port}-*.json'), key=lambda p:p.stat().st_mtime, reverse=True)
            total = 0
            for index, item in enumerate(paths):
                total += item.stat().st_size
                if index >= 8 or total > self.max_bytes or item.stat().st_mtime < time.time()-self.retention:
                    item.unlink()
            index = self.root / f'http-incidents-{self.port}.json'
            if index.exists():
                try:
                    rows = json.loads(index.read_text(encoding='utf-8')) if index.stat().st_size <= 65536 else []
                    recent = [r for r in rows if r['at'] >= time.time()-self.retention][-8:]
                except (OSError, ValueError, TypeError, KeyError): rows, recent = None, []
                if rows != recent: atomic_json(index, recent)

    def maintenance(self, hours=1, port=None):
        rows = []
        for number in ([port] if port else range(8180, 8188)):
            path = self.root / f'maintenance-{number}.json'
            try:
                if path.stat().st_size > 1024 * 1024: continue
                rows.extend(r for r in json.loads(path.read_text(encoding='utf-8'))
                            if r['at'] >= time.time() - hours * 3600)
            except (OSError, ValueError, KeyError, TypeError): continue
        return rows


def worker_evidence(path, port, pid, now, proc=Path('/proc')):
    """A stale file or reused PID cannot establish thread death."""
    try:
        sample = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return 'unknown', None
    return validate_worker(sample, port, pid, now, proc)


def validate_worker(sample, port, pid, now, proc=Path('/proc')):
    try:
        ticks = (proc / str(pid) / 'stat').read_text().rsplit(')', 1)[1].split()[19]
        epoch = sample['worker_epoch']
        if (sample['schema_version'] != 1 or sample['port'] != port or sample['pid'] != pid
                or sample['lifecycle'] != f'{pid}:{ticks}' or not 0 <= now - sample['at'] <= 15
                or not isinstance(epoch, str) or len(epoch) != 32
                or any(c not in '0123456789abcdef' for c in epoch)):
            return 'unknown', None
        if sample['thread'] in ('dead', 'identity_conflict'):
            return sample['thread'], epoch
        if sample['thread'] == 'alive':
            return ('blocked' if sample['phase'] == 'blocked' else 'alive'), epoch
        if sample['thread'] == 'unobserved':
            return ('startup_timeout' if now - sample['started_at'] >= 300 else 'starting'), epoch
    except (OSError, ValueError, TypeError, KeyError, IndexError, OverflowError):
        pass
    return 'unknown', None
