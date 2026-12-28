"""Resolve one orphaned no-artifacts duplicate on a stopped worker snapshot.

Keep both versions in a private evidence database. Only the already indexed,
newer failed manifest may survive. No retries or provider calls are performed.
"""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3

from repair_worker_snapshot import require, validate

TABLE = 'scheduler_cloud_tasks'
PK = 'sqlite_autoindex_scheduler_cloud_tasks_1'


def recover(folder, orphan, survivor, sequence):
    folder = folder.resolve()
    path = folder / 'scheduler.sqlite3'
    raw = folder / 'raw' / path.name
    require(raw.is_file() and path.is_file() and not path.is_symlink()
            and not path.samefile(raw) and path.stat().st_nlink == 1
            and (folder / 'displaced-worker-page.bin').is_file(), 'expected a worker snapshot')
    evidence = folder / f'cloud-duplicate-{orphan}-{survivor}.sqlite3'
    with closing(sqlite3.connect(path.as_uri() + '?mode=rw', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('BEGIN EXCLUSIVE')
        require(not db.execute('SELECT 1 FROM scheduler_workers').fetchone(), 'workers present')
        require(not db.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' AND tbl_name=?",
                               (TABLE,)).fetchone(), 'unexpected trigger')
        for (table,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'"):
            require(not db.execute('SELECT 1 FROM pragma_foreign_key_list(?) WHERE "table"=?',
                                   (table, TABLE)).fetchone(), 'dependent foreign key')
        rows = db.execute('SELECT rowid,* FROM scheduler_cloud_tasks NOT INDEXED '
                          'ORDER BY rowid').fetchall()
        by_id = {row['rowid']: row for row in rows}
        old, new = by_id[orphan], by_id[survivor]
        allowed = {'rowid', 'cloud_status', 'manifest_upload_status', 'manifest_attempt_count',
                   'manifest_next_attempt_at', 'last_error', 'created_at', 'updated_at', 'completed_at'}
        require(all(old[k] == new[k] for k in old.keys() if k not in allowed), 'different payloads')
        require(old['generation_status'] == 'failed' and old['cloud_status'] == 'no_artifacts'
                and old['artifact_count'] == old['uploaded_count'] == old['failed_count'] == 0
                and old['manifest_attempt_count'] == 0 and new['cloud_status'] == 'cloud_failed'
                and new['manifest_upload_status'] == 'failed' and new['completed_at'] is not None
                and old['updated_at'] < new['created_at'] <= new['updated_at'], 'ambiguous duplicate')
        prompt = old['prompt_id']
        require([r[0] for r in db.execute(f'SELECT rowid FROM {TABLE} INDEXED BY {PK} '
                                         'WHERE prompt_id=?', (prompt,))] == [survivor], 'wrong index owner')
        require(db.execute("SELECT 1 FROM scheduler_jobs WHERE sequence=? AND prompt_id=? AND status='failed'",
                           (sequence, prompt)).fetchone(), 'job mismatch')
        for table in ('scheduler_cloud_calls', 'scheduler_cloud_artifacts'):
            require(not db.execute(f'SELECT 1 FROM {table} NOT INDEXED WHERE prompt_id=?',
                                   (prompt,)).fetchone(), 'linked calls or artifacts')
        kept = [tuple(row) for row in rows if row['rowid'] != orphan]
        require(len({row[1] for row in kept}) == len(kept) and all(row[1] for row in kept),
                'additional duplicates or empty key')
        fd = os.open(evidence, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        columns = ','.join('"' + name.replace('"', '""') + '"' for name in old.keys())
        params = ','.join('?' for _ in old)
        with closing(sqlite3.connect(evidence)) as archive:
            archive.execute(f'CREATE TABLE evidence({columns})')
            archive.executemany(f'INSERT INTO evidence VALUES({params})', [tuple(old), tuple(new)])
            archive.commit()
            require(archive.execute('SELECT * FROM evidence ORDER BY _rowid_').fetchall()
                    == [tuple(old), tuple(new)], 'evidence mismatch')
        # Clear in one transaction. A per-row DELETE can fail on the missing index keys.
        db.execute('DELETE FROM scheduler_cloud_tasks')
        db.executemany(f'INSERT INTO {TABLE}({columns}) VALUES({params})', kept)
        db.execute('REINDEX scheduler_cloud_tasks')
        require([tuple(r) for r in db.execute('SELECT rowid,* FROM scheduler_cloud_tasks '
                                               'NOT INDEXED ORDER BY rowid')] == kept, 'row mismatch')
        require([r[0] for r in db.execute('PRAGMA integrity_check(scheduler_cloud_tasks)')] == ['ok'],
                'cloud task check failed')
        db.commit()
        require(db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0, 'checkpoint busy')
        print('Verified all retained rows:', len(kept), flush=True)
    validate(path)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    for field in ('orphan', 'survivor', 'sequence'):
        parser.add_argument(field, type=int)
    recover(**vars(parser.parse_args()))
