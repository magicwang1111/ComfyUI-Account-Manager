"""Minute resource integrals and idempotent hourly retention in the monitor DB.

Only observed intervals are retained. A sample may describe at most one
configured interval; a restart never extends a sample from the former process.
"""

import bisect
import math
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo


METRICS = ('cpu_percent', 'memory_percent', 'memory_available', 'memory_used',
           'swap_percent', 'disk_free', 'queued', 'running', 'waiting')
HOST_VALUES = tuple(name + suffix for name in METRICS for suffix in ('_sum', '_seconds', '_peak'))
PORT_VALUES = ('sample_seconds', 'known_seconds', 'online_seconds', 'determinate_seconds',
               'busy_seconds', 'unknown_seconds', 'cpu_sum', 'cpu_seconds', 'cpu_peak',
               'rss_sum', 'rss_seconds', 'rss_peak')


def _finite(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def _bucket_edges(start, end, grain, timezone):
    zone = ZoneInfo(timezone)
    local = datetime.fromtimestamp(start, zone)
    if grain == 'day':
        local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    elif grain == 'hour':
        local = local.replace(minute=0, second=0, microsecond=0)
    else:
        raise ValueError('invalid grain')
    edges = [max(start, local.timestamp())]
    while edges[-1] < end:
        # Day lengths can vary at DST boundaries. Hour buckets use real hours
        # so the repeated autumn hour remains a separate bucket.
        local = (datetime.fromtimestamp(local.timestamp() + 3600, zone) if grain == 'hour'
                 else local + timedelta(days=1))
        edges.append(min(end, local.timestamp()))
        if len(edges) > 10000:
            raise ValueError('time range too large')
    return edges


class ResourceHistory:
    def __init__(self, path, interval=5, minute_days=30, hour_days=365):
        self.path = Path(path)
        self.interval = float(interval)
        if self.interval <= 0 or minute_days <= 0 or hour_days < minute_days:
            raise ValueError('invalid resource retention or interval')
        self.minute_days, self.hour_days = float(minute_days), float(hour_days)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._previous = None
        self._integrated_until = None
        self.buffer_minutes = 120
        self.dropped_intervals = 0
        self._pending = {'host': {}, 'port': {}, 'owner': {}}
        with closing(self._connect()) as db:
            # This check complements Store's schema-version guard: resource
            # tables must not create themselves inside an unrecognised DB.
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if any(name.startswith('scheduler_') for name in names):
                raise ValueError('resource history cannot use a scheduler database')
            if 'monitor_meta' in names:
                version = db.execute("SELECT value FROM monitor_meta WHERE key='schema_version'").fetchone()
                if version and version[0] != '1':
                    raise ValueError('unsupported monitor schema version')
            for span in ('minute', 'hour'):
                host_columns = ','.join(name + ' REAL' for name in HOST_VALUES)
                db.execute(f'CREATE TABLE IF NOT EXISTS host_{span} ('
                           f'bucket INTEGER PRIMARY KEY, first REAL, last REAL, samples INTEGER, {host_columns})')
                port_columns = ','.join(name + ' REAL' for name in PORT_VALUES)
                db.execute(f'CREATE TABLE IF NOT EXISTS port_{span} ('
                           f'bucket INTEGER, port INTEGER, first REAL, last REAL, samples INTEGER, {port_columns},'
                           'PRIMARY KEY(bucket,port))')
                db.execute(f'CREATE TABLE IF NOT EXISTS owner_{span} ('
                           'bucket INTEGER,port INTEGER,owner_id TEXT,first REAL,last REAL,seconds REAL,'
                           'PRIMARY KEY(bucket,port,owner_id))')
                db.execute(f'CREATE INDEX IF NOT EXISTS owner_{span}_owner ON owner_{span}(owner_id,bucket)')
            db.commit()

    def _connect(self):
        db = sqlite3.connect(str(self.path), timeout=2)
        db.row_factory = sqlite3.Row
        deadline = time.monotonic() + 8
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
        return db

    @staticmethod
    def _blank(first, last, fields):
        return dict(first=first, last=last, samples=0, **{key: None if key.endswith('_peak') else 0.0
                                                       for key in fields})

    @staticmethod
    def _add_metric(row, metric, value, seconds):
        if _finite(value):
            row[metric + '_sum'] += value * seconds
            row[metric + '_seconds'] += seconds
            peak = row[metric + '_peak']
            row[metric + '_peak'] = max(value, peak) if peak is not None else value

    def observe(self, snapshot):
        with self._lock:
            previous, self._previous = self._previous, snapshot
            if previous is None or snapshot['at'] <= previous['at']:
                return
            old_at = float(previous['at'])
            start = max(old_at, self._integrated_until or old_at)
            end = min(float(snapshot['at']), old_at + self.interval)
            while start < end:
                bucket = int(start // 60) * 60
                stop = min(end, bucket + 60)
                self._integrate(previous, bucket, start, stop)
                start = stop
                self._integrated_until = stop
            self._trim_buffer()
            # Minute rows are persisted on boundary crossing. A crash loses
            # only the unflushed current minute, represented as a gap.
            if int(previous['at'] // 60) != int(snapshot['at'] // 60):
                self.flush()

    def _trim_buffer(self):
        minutes = sorted(self._pending['host'])
        if len(minutes) <= self.buffer_minutes:
            return
        cutoff = minutes[-self.buffer_minutes]
        for kind, pending in self._pending.items():
            for key in list(pending):
                bucket = key if kind == 'host' else key[0]
                if bucket < cutoff:
                    if kind == 'host':
                        self.dropped_intervals += pending[key]['samples']
                    del pending[key]

    def _integrate(self, snapshot, bucket, start, end):
        seconds = end - start
        host = self._pending['host'].setdefault(bucket, self._blank(start, end, HOST_VALUES))
        host['first'], host['last'] = min(host['first'], start), max(host['last'], end)
        host['samples'] += 1
        values = dict(snapshot.get('host') or {})
        disks = values.get('disks', [])
        values['disk_free'] = (sum(d['free'] for d in disks)
                               if disks and all(_finite(d.get('free')) for d in disks) else None)
        counts = snapshot.get('counts')
        for name in ('queued', 'running', 'waiting'):
            values[name] = counts.get(name, 0) if counts is not None else None
        for name in METRICS:
            self._add_metric(host, name, values.get(name), seconds)
        for instance in snapshot.get('instances', []):
            port = int(instance['port'])
            key = (bucket, port)
            row = self._pending['port'].setdefault(key, self._blank(start, end, PORT_VALUES))
            row['first'], row['last'] = min(row['first'], start), max(row['last'], end)
            row['samples'] += 1
            row['sample_seconds'] += seconds
            connection, state = instance.get('connection'), instance.get('work_state')
            known = connection in ('online', 'unregistered', 'process_exited', 'heartbeat_timeout')
            online = connection == 'online'
            determinate = online and state in ('idle', 'busy') and instance.get('identity_verified', False)
            busy = determinate and state == 'busy'
            row['known_seconds'] += seconds if known else 0
            row['online_seconds'] += seconds if online else 0
            row['determinate_seconds'] += seconds if determinate else 0
            row['busy_seconds'] += seconds if busy else 0
            row['unknown_seconds'] += seconds if not known or online and not determinate else 0
            self._add_metric(row, 'cpu', instance.get('cpu_percent'), seconds)
            self._add_metric(row, 'rss', instance.get('rss_bytes'), seconds)
            owner_id = instance.get('owner_id')
            if busy and owner_id is not None and instance.get('identity_verified', False):
                owner_key = (bucket, port, str(owner_id))
                owner = self._pending['owner'].setdefault(owner_key, dict(first=start,last=end,seconds=0.0))
                owner['first'], owner['last'] = min(owner['first'], start), max(owner['last'], end)
                owner['seconds'] += seconds

    def flush(self):
        with self._lock:
            if not any(self._pending.values()):
                return
            with closing(self._connect()) as db, db:
                for kind, pending in self._pending.items():
                    dirty_hours = sorted({(key if kind == 'host' else key[0]) // 3600 * 3600
                                          for key in pending})
                    # A late flush invalidates the entire hour atomically with
                    # its minute update. Reports fall back to minute components
                    # until the completed hour is rebuilt.
                    db.executemany(f'DELETE FROM {kind}_hour WHERE bucket=?', [(h,) for h in dirty_hours])
                    keys = ('bucket',) if kind == 'host' else (('bucket', 'port') if kind == 'port'
                                                               else ('bucket', 'port', 'owner_id'))
                    fields = ('first', 'last', 'seconds') if kind == 'owner' else (
                        ('first', 'last', 'samples') + (HOST_VALUES if kind == 'host' else PORT_VALUES))
                    updates = []
                    for field in fields:
                        if field == 'first':
                            expression = f'min({field}, excluded.{field})'
                        elif field == 'last':
                            expression = f'max({field}, excluded.{field})'
                        elif field.endswith('_peak'):
                            expression = (f'CASE WHEN {field} IS NULL THEN excluded.{field} '
                                          f'WHEN excluded.{field} IS NULL THEN {field} '
                                          f'ELSE max({field}, excluded.{field}) END')
                        else:
                            expression = f'{field} + excluded.{field}'
                        updates.append(field + '=' + expression)
                    columns = keys + fields
                    sql = (f'INSERT INTO {kind}_minute ({",".join(columns)}) '
                           f'VALUES ({",".join("?" for _ in columns)}) '
                           f'ON CONFLICT({",".join(keys)}) DO UPDATE SET {",".join(updates)}')
                    db.executemany(sql, [((key,) if kind == 'host' else key) + tuple(row[f] for f in fields)
                                         for key, row in pending.items()])
            self._pending = {'host': {}, 'port': {}, 'owner': {}}

    def cleanup(self, now=None):
        now = time.time() if now is None else float(now)
        with self._lock:
            self.flush()
            hour_end = int(now // 3600) * 3600
            # Retain complete hours of minute detail; never delete half an
            # hour and subsequently overwrite a complete hourly aggregate.
            minute_cutoff = int((now - self.minute_days * 86400) // 3600) * 3600
            hour_cutoff = int((now - self.hour_days * 86400) // 3600) * 3600
            with closing(self._connect()) as db, db:
                for kind in ('host', 'port', 'owner'):
                    dimensions = [] if kind == 'host' else ['port'] + (['owner_id'] if kind == 'owner' else [])
                    fields = ('seconds',) if kind == 'owner' else ('samples',) + (
                        HOST_VALUES if kind == 'host' else PORT_VALUES)
                    expressions = ['CAST(bucket / 3600 AS INTEGER) * 3600'] + dimensions + ['min(first)', 'max(last)']
                    expressions += [('max' if f.endswith('_peak') else 'sum') + '(' + f + ')' for f in fields]
                    columns = ['bucket'] + dimensions + ['first', 'last'] + list(fields)
                    group = ','.join(['CAST(bucket / 3600 AS INTEGER)'] + dimensions)
                    # flush invalidates the affected hour atomically. Preserve
                    # existing aggregates instead of rewriting every retained hour.
                    db.execute(f'INSERT OR IGNORE INTO {kind}_hour ({",".join(columns)}) '
                               f'SELECT {",".join(expressions)} FROM {kind}_minute '
                               f'WHERE bucket < ? GROUP BY {group}', (hour_end,))
                    db.execute(f'DELETE FROM {kind}_minute WHERE bucket < ?', (minute_cutoff,))
                    db.execute(f'DELETE FROM {kind}_hour WHERE bucket < ?', (hour_cutoff,))

    @staticmethod
    def _port_result(port, row, duration):
        known, online = row.get('known_seconds', 0), row.get('online_seconds', 0)
        determinate = row.get('determinate_seconds', 0)
        return dict(port=port, coverage=known / duration if duration else None,
                    online_rate=online / known if known else None,
                    busy_rate=row.get('busy_seconds', 0) / determinate if determinate else None,
                    known_seconds=known, online_seconds=online,
                    determinate_seconds=determinate,
                    busy_seconds=row.get('busy_seconds', 0),
                    unknown_seconds=row.get('unknown_seconds', 0),
                    samples=row.get('samples', 0),
                    cpu_percent=row.get('cpu_sum', 0) / row['cpu_seconds'] if row.get('cpu_seconds') else None,
                    rss_bytes=row.get('rss_sum', 0) / row['rss_seconds'] if row.get('rss_seconds') else None)

    def series(self, start, end, grain='hour', timezone='Asia/Shanghai', owner_id=None):
        start, requested_end = float(start), float(end)
        end = min(requested_end, time.time())
        if not all(map(math.isfinite, (start, end))) or end <= start:
            raise ValueError('invalid time range')
        edges = _bucket_edges(start, end, grain, timezone)
        local_start = datetime.fromtimestamp(start, ZoneInfo(timezone))
        aligned = local_start.replace(minute=0, second=0, microsecond=0)
        if grain == 'day':
            aligned = aligned.replace(hour=0)
        step = 3600 if grain == 'hour' else 86400
        origin = aligned.timestamp()
        # Use SQLite arithmetic for regular local buckets (including Shanghai).
        # A range crossing variable-length local days retains the timezone-aware
        # callback. Avoiding a Python call for every minute materially improves
        # 30-day reports while keeping exactly the same aggregation boundaries.
        regular = all(abs(edge - (origin + index * step)) < .00001
                      for index, edge in enumerate(edges[1:-1], 1))
        def bucket_sql(column):
            return (f'CAST((({column}) - {origin!r}) / {step} AS INTEGER)' if regular
                    else f'report_bucket({column})')
        with self._lock:
            self.flush()
        buckets = [dict(start=left, end=right, samples=0, coverage=0.0, instances=[], owner_seconds=None,
                        **{name: None for name in METRICS},
                        **{name.removesuffix('_percent') + '_peak': None for name in METRICS})
                   for left, right in zip(edges, edges[1:])]
        port_totals, owners, owner_buckets = {}, {}, {}
        precision_limited = False
        covered_start, covered_end = None, None
        with closing(self._connect()) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            db.create_function('report_bucket', 1, lambda at: min(len(buckets) - 1,
                                                                max(0, bisect.bisect_right(edges, at) - 1)))
            for kind in ('host', 'port', 'owner'):
                # Completed hourly integrals are exactly the sum of minute
                # components, not averages of averages. Use only whole hours
                # fitting one output bucket, with minute fallback everywhere
                # else. flush() invalidates stale hours in the same transaction.
                hour_scope = (f'bucket >= {start!r} AND bucket + 3600 <= {end!r} AND '
                              + bucket_sql('bucket') + ' = ' + bucket_sql('bucket + 3599.999999'))
                selected_hours = [row[0] for row in db.execute(
                    f'SELECT DISTINCT bucket FROM {kind}_hour WHERE {hour_scope} ORDER BY bucket')]
                # Read only the uncovered minute ranges. A NOT IN predicate
                # would still walk 345,600 minute rows for a 30-day/8-port
                # report even when every hour already has exact components.
                cursor, tables = int(start // 60) * 60, []
                for hour in selected_hours:
                    if cursor < hour:
                        tables.append((f'{kind}_minute', cursor, hour))
                    cursor = max(cursor, hour + 3600)
                if cursor < end:
                    tables.append((f'{kind}_minute', cursor, end))
                tables.append((f'{kind}_hour', start - 3600, end))
                for table, low, high in tables:
                    if high <= low:
                        continue
                    condition = 'bucket >= ? AND bucket < ? AND first >= ? AND last <= ?'
                    params = (low, high, start, end)
                    crosses_bucket = bucket_sql('first') + ' != ' + bucket_sql('last - 0.000001')
                    # UTC hourly archives can cross local hour/day boundaries
                    # (for example Asia/Kathmandu). Their component integrals
                    # cannot be divided without inventing a distribution.
                    extra_skip = ' OR NOT (' + hour_scope + ')' if table.endswith('_hour') else ''
                    if table.endswith('_hour'):
                        condition += ' AND (' + hour_scope + ') AND NOT (' + crosses_bucket + ')'
                    no_fallback = (f' AND NOT EXISTS (SELECT 1 FROM {kind}_minute m '
                                   f'WHERE m.bucket >= {table}.bucket AND m.bucket < {table}.bucket + 3600)'
                                   if table.endswith('_hour') else '')
                    span = 3600 if table.endswith('_hour') else 60
                    # Only buckets containing a non-aligned report edge can be
                    # partially excluded. Probe those indexed keys rather than
                    # rescanning every minute just to determine a warning flag.
                    boundaries = sorted({int(edge // span) * span for edge in edges
                                         if edge != int(edge // span) * span})
                    skipped = None
                    if boundaries:
                        boundary_sql = ','.join(str(value) for value in boundaries)
                        skipped = db.execute(f'SELECT 1 FROM {table} WHERE bucket IN ({boundary_sql}) '
                                             f'AND last > ? AND first < ? AND (first < ? OR last > ?{extra_skip}){no_fallback} LIMIT 1',
                                             (start, end, start, end)).fetchone()
                    precision_limited = precision_limited or skipped is not None
                    if kind == 'host':
                        fields = ['min(first) AS first', 'max(last) AS last', 'sum(samples) AS samples']
                        fields += [('max' if f.endswith('_peak') else 'sum') + f'({f}) AS {f}' for f in HOST_VALUES]
                        rows = db.execute(f'SELECT {bucket_sql("first")} AS b,{",".join(fields)} FROM {table} '
                                          f'WHERE {condition} GROUP BY b', params)
                        for row in rows:
                            b = buckets[row['b']]
                            b['samples'] += row['samples']
                            covered_start = min(covered_start, row['first']) if covered_start is not None else row['first']
                            covered_end = max(covered_end, row['last']) if covered_end is not None else row['last']
                            for metric in METRICS:
                                key = '_' + metric
                                accum = b.setdefault(key, [0.0, 0.0, None])
                                accum[0] += row[metric + '_sum'] or 0
                                accum[1] += row[metric + '_seconds'] or 0
                                peak = row[metric + '_peak']
                                if peak is not None:
                                    accum[2] = max(accum[2], peak) if accum[2] is not None else peak
                    elif kind == 'port':
                        fields = ['sum(samples) AS samples'] + [
                            ('max' if f.endswith('_peak') else 'sum') + f'({f}) AS {f}' for f in PORT_VALUES]
                        rows = db.execute(f'SELECT {bucket_sql("first")} AS b,port,{",".join(fields)} FROM {table} '
                                          f'WHERE {condition} GROUP BY b,port', params)
                        for row in rows:
                            b = buckets[row['b']]
                            port = row['port']
                            accum = b.setdefault('_ports', {}).setdefault(port, {})
                            total = port_totals.setdefault(port, {})
                            for key in ('samples',) + PORT_VALUES:
                                if key.endswith('_peak'):
                                    continue
                                accum[key] = accum.get(key, 0) + (row[key] or 0)
                                total[key] = total.get(key, 0) + (row[key] or 0)
                    else:
                        owner_where = ' AND owner_id = ?' if owner_id is not None else ''
                        owner_params = params + (str(owner_id),) if owner_id is not None else params
                        rows = db.execute(f'SELECT {bucket_sql("first")} AS b,owner_id,sum(seconds) AS seconds '
                                          f'FROM {table} WHERE {condition}{owner_where} GROUP BY b,owner_id', owner_params)
                        for row in rows:
                            owners[row['owner_id']] = owners.get(row['owner_id'], 0) + row['seconds']
                            owner_buckets[row['b']] = owner_buckets.get(row['b'], 0) + row['seconds']
        for index, b in enumerate(buckets):
            duration = b['end'] - b['start']
            valid_seconds = []
            for metric in METRICS:
                accum = b.pop('_' + metric, [0, 0, None])
                b[metric] = accum[0] / accum[1] if accum[1] else None
                b[metric.removesuffix('_percent') + '_peak'] = accum[2]
                if metric in ('cpu_percent', 'memory_percent'):
                    valid_seconds.append(accum[1])
            b['coverage'] = max(valid_seconds) / duration if duration and valid_seconds else 0.0
            b['instances'] = [self._port_result(port, row, duration) for port, row in sorted(b.pop('_ports', {}).items())]
            # No occupancy observation is not a measured zero. A user with no
            # busy rows can have zero only when instances were observable.
            observed = any(row['determinate_seconds'] + row['known_seconds'] - row['online_seconds'] > 0
                           for row in b['instances'])
            b['owner_seconds'] = owner_buckets.get(index, 0.0) if observed else None
        instances = [self._port_result(port, row, end - start) for port, row in sorted(port_totals.items())]
        measured = any(row['determinate_seconds'] + row['known_seconds'] - row['online_seconds'] > 0
                       for row in instances)
        coverage = sum(b['coverage'] * (b['end'] - b['start']) for b in buckets) / (end - start)
        return dict(buckets=buckets, instances=instances, owners=owners,
                    owner_seconds=sum(owners.values()) if measured else None, coverage=coverage,
                    coverage_start=covered_start, coverage_end=covered_end,
                    precision_limited=precision_limited, requested_end=requested_end,
                    effective_end=end, occupancy_estimate=True,
                    note='资源只覆盖实际采样；占用为采样估算。边界不足时舍弃无法精确切分的分钟或小时。')
