"""Offline import of historical metadata. Never point this at a running scheduler.

Use an independent copy with WAL sidecars. Extract as the quarantine reviewer,
then transfer ONLY the new archive to the monitor account for import. Neither
step requires access to the authentication store or network services.
"""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time

from .diagnostics import TERMINAL
from .source import Source, safe_job_times
from .store import JOB_COLUMNS, Store

PREFIX = 'legacy-'
LABEL = re.compile(r'[A-Za-z0-9_\u4e00-\u9fff]{1,24}')


def readonly(path, table):
    if path.is_symlink() or not path.is_file():
        raise ValueError('expected a local database copy')
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA trusted_schema=OFF')
        if not db.execute("SELECT 1 FROM pragma_table_list WHERE schema='main' AND name=? AND type='table'", (table,)).fetchone():
            raise ValueError('unexpected source schema')
        return db
    except Exception:
        db.close()
        raise


def token(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 256:
        raise ValueError('invalid historical identifier')
    return sha256(value.encode()).hexdigest()[:24]


def identity(owner, names):
    return PREFIX + names.get(owner, '匿名') + '-' + token(owner)


def number(value, maximum=10**15):
    return value if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= maximum else None


def extract_uploads(source, output):
    names = {}
    rows = []
    for path in sorted(source.glob('uploads-*.sqlite3')):
        match = re.fullmatch(r'uploads-(\d{1,5})', path.stem)
        if not match or not 1 <= int(match[1]) <= 65535:
            raise ValueError('invalid port')
        port = int(match[1])
        with closing(readonly(path, 'uploads')) as db:
            for uid, at, owner, raw in db.execute('SELECT id,at,owner,substr(data,1,65537) FROM uploads'):
                if len(raw) > 65536 or not number(at, time.time()):
                    raise ValueError('invalid upload metadata')
                data = json.loads(raw)
                if data.get('authenticated_user_id') != owner or data.get('instance_port') != port:
                    raise ValueError('inconsistent upload ownership')
                label = data.get('authenticated_username')
                if isinstance(label, str) and LABEL.fullmatch(label):
                    names.setdefault(owner, set()).add(label)
                stage = data.get('stage')
                if stage not in ('completed', 'failed'):
                    stage = 'unknown_interrupted'
                safe = {key: number(data.get(key)) for key in (
                    'body_bytes', 'file_bytes', 'file_count', 'file_average_bps', 'file_receive_seconds',
                    'body_average_bps', 'receive_seconds', 'post_receive_seconds', 'handler_completed_at', 'http_status')}
                elapsed = number(data.get('duration_seconds'), 30 * 86400)
                if elapsed is None and stage != 'unknown_interrupted':
                    raise ValueError('invalid upload duration')
                safe.update(upload_id=PREFIX + token(uid), started_at=at, instance_port=port,
                            stage=stage, success={'completed': True, 'failed': False}.get(stage),
                            files=[], diagnostics=[], curve=[], duration_seconds=elapsed,
                            slow=data.get('slow') is True, request_source='unknown', archived=True)
                rows.append((owner, safe))
    # A label is a historical hint only. It is never looked up in the account store.
    labels = {owner: next(iter(values)) for owner, values in names.items() if len(values) == 1}
    output.mkdir(mode=0o700)
    for owner, row in rows:
        row.update(authenticated_user_id=identity(owner, labels),
                   authenticated_username='历史 · ' + labels.get(owner, token(owner)[:8]))
    for port in {r['instance_port'] for _, r in rows}:
        with closing(sqlite3.connect(output / f'uploads-{port}.sqlite3')) as db, db:
            db.execute('CREATE TABLE uploads(id TEXT PRIMARY KEY, at REAL, owner TEXT, updated REAL, data TEXT)')
            db.execute('CREATE INDEX uploads_time ON uploads(at)')
            db.executemany('INSERT INTO uploads VALUES(?,?,?,?,?)', (
                (r['upload_id'], r['started_at'], r['authenticated_user_id'], r['started_at'], json.dumps(r, allow_nan=False))
                for _, r in rows if r['instance_port'] == port))
    print(json.dumps(dict(uploads=len(rows), labeled_owners=len(labels))), flush=True)
    return labels


def extract(source, archive):
    archive.mkdir(mode=0o700)
    names = extract_uploads(source, archive / 'legacy-uploads')
    target = Store(archive / 'jobs.sqlite3')
    path = source / 'scheduler.sqlite3'
    with closing(readonly(path, 'scheduler_jobs')) as db, closing(sqlite3.connect(target.path)) as out:
        projection = Source(path).projection(db, errors=False)
        # No error strings, workflow payloads, request headers, callbacks, URLs or API logs.
        source_rows = db.execute(f'SELECT {projection} FROM scheduler_jobs NOT INDEXED')
        total = skipped = 0
        now = time.time()
        out.execute('BEGIN')
        while batch := source_rows.fetchmany(500):
            rows = []
            for record in batch:
                total += 1
                if record['status'] not in TERMINAL:
                    skipped += 1
                    continue
                if not number(record['submitted_at'], now) or type(record['sequence']) is not int or record['sequence'] <= 0:
                    raise ValueError('invalid job chronology')
                job = safe_job_times(dict(record))
                job.update(sequence=-record['sequence'], prompt_id=PREFIX + token(record['prompt_id']),
                           owner_id=identity(record['owner_id'], names), retry_source=None,
                           request_source=record['request_source'] if record['request_source'] in ('web', 'api', 'internal') else 'unknown',
                           wait_round=int(number(record['wait_round'], 100000) or 0))
                for key in ('worker_port', 'ingress_port'):
                    if type(job[key]) is not int or not 1 <= job[key] <= 65535:
                        job[key] = None
                rows.append(job)
            Store.upsert(out, rows, now)
        count = out.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
        if count != total - skipped or not count:
            raise ValueError('empty or duplicate archive')
        out.execute("UPDATE jobs SET diagnostic_source='legacy', summary='历史 · ' || summary, diagnostic_attempts=3, "
                    "message_state=CASE WHEN status='failed' THEN 'missing' END")
        out.commit()
        # The reviewed copy must be self-contained and openable from a read-only directory.
        if out.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
            raise RuntimeError('could not consolidate archive')
        print(json.dumps(dict(source=total, jobs=count, excluded_nonterminal=skipped)), flush=True)


def apply(archive, target, backup):
    """Apply a reviewed archive once. Caller must use a new backup path per run."""
    with closing(readonly(archive / 'jobs.sqlite3', 'jobs')) as src, closing(sqlite3.connect(
            target.resolve().as_uri() + '?mode=rw', uri=True, timeout=15)) as dst:
        if dst.execute("SELECT value FROM monitor_meta WHERE key='schema_version'").fetchone() != ('1',):
            raise ValueError('not a monitor database')
        if dst.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'scheduler_%'").fetchone():
            raise ValueError('refuse scheduler destination')
        if src.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('archive failed integrity check')
        backup.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(backup)) as copy:
            dst.backup(copy)
            if copy.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('backup failed integrity check')
        columns = ','.join(JOB_COLUMNS)
        values = ','.join('?' for _ in JOB_COLUMNS)
        insert = f'INSERT INTO jobs({columns}) VALUES({values})'
        select = f'SELECT {columns} FROM jobs ORDER BY sequence'
        with dst:
            dst.execute('BEGIN IMMEDIATE')
            existing = dst.execute(select.replace('FROM jobs', 'FROM jobs WHERE sequence<0'))
            count = 0
            for row in src.execute(select):
                if (row['sequence'] >= 0 or row['status'] not in TERMINAL or row['diagnostic_attempts'] != 3
                        or not row['prompt_id'].startswith(PREFIX) or not row['owner_id'].startswith(PREFIX)
                        or row['diagnostic_source'] != 'legacy' or row['error_message'] is not None):
                    raise ValueError('unexpected historical record')
                previous = existing.fetchone()
                if previous is not None and previous != tuple(row):
                    raise ValueError('different archive already installed')
                if previous is None:
                    dst.execute(insert, tuple(row))
                count += 1
            if not count or existing.fetchone() or count != dst.execute('SELECT count(*) FROM jobs WHERE sequence<0').fetchone()[0]:
                raise ValueError('archive reconciliation failed')
            inserted = dst.total_changes
            dst.execute("INSERT INTO monitor_meta(key,value) VALUES('legacy_total',?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(count),))
        print(json.dumps(dict(verified=count, inserted=inserted)), flush=True)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument('--extract', type=Path, metavar='STAGING')
    modes.add_argument('--apply', nargs=2, type=Path, metavar=('MONITOR', 'BACKUP'))
    args = parser.parse_args()
    if args.extract:
        extract(args.extract, args.archive)
    else:
        apply(args.archive, *args.apply)
