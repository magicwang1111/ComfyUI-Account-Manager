"""Recover a lost worker registry on an offline disposable snapshot only.

The live services must remain stopped. Only handles a rowid worker table
whose single root was overwritten by a leaf index. Never edits the raw copy.
A nonzero exit leaves an untrusted candidate. Never promote it.
"""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import time


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def validate(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA mmap_size=1073741824')
        print('Checking database', time.ctime(), flush=True)
        errors = db.execute('PRAGMA integrity_check').fetchall()
        if errors != [('ok',)]:
            for row in errors[:100]:
                print(row[0][:500], flush=True)
            raise RuntimeError('integrity check failed')
        require(not db.execute('PRAGMA foreign_key_check').fetchone(), 'foreign key error')
        require(db.execute('SELECT count(*) FROM scheduler_workers').fetchone() == (0,),
                'registry not empty')
        print('Integrity and foreign keys OK', time.ctime(), flush=True)


def repair(directory):
    path = directory.resolve() / 'scheduler.sqlite3'
    raw = path.parent / 'raw' / path.name
    require(path.is_file() and raw.is_file() and not path.is_symlink(), 'snapshot required')
    require(path.stat().st_nlink == 1 and not path.samefile(raw), 'not an independent copy')
    require(path.stat().st_size == raw.stat().st_size, 'unexpected database size change')
    for suffix in ('-journal', '-wal', '-shm'):
        require(not Path(str(path) + suffix).exists(), 'checkpoint and close working copy first')
    with closing(sqlite3.connect(path.as_uri() + '?immutable=1', uri=True)) as db:
        size = db.execute('PRAGMA page_size').fetchone()[0]
        rows = db.execute("SELECT type,rootpage,sql FROM sqlite_schema "
                          "WHERE tbl_name='scheduler_workers'").fetchall()
        require(len(rows) == 1 and rows[0][0] == 'table', 'unexpected registry schema')
        _, page, sql = rows[0]
        require(page > 1 and 'port INTEGER PRIMARY KEY' in sql and 'WITHOUT ROWID' not in sql.upper(),
                'unexpected worker key')
        require(db.execute('SELECT count(*) FROM sqlite_schema WHERE rootpage=?',
                           (page,)).fetchone() == (1,), 'shared root')
        try:
            db.execute('SELECT port FROM scheduler_workers NOT INDEXED').fetchall()
        except sqlite3.DatabaseError as exc:
            require(exc.sqlite_errorcode & 255 == sqlite3.SQLITE_CORRUPT, 'unexpected read error')
        else:
            raise RuntimeError('worker table readable, refusing reset')
    with closing(sqlite3.connect(':memory:')) as temp:
        temp.execute(f'PRAGMA page_size={size}')
        temp.execute('CREATE TABLE empty_registry(port INTEGER PRIMARY KEY)')
        blank = temp.serialize()[size:2*size]
        require(len(blank) == size and blank[0] == 13, 'invalid replacement page')
    offset = (page - 1) * size
    with path.open('r+b') as f:
        require(f.read(21)[20] == 0, 'reserved bytes unsupported')
        f.seek(offset)
        old = f.read(size)
        require(len(old) == size and old[0] == 10, 'expected a leaf index page')
        with (directory / 'displaced-worker-page.bin').open('xb') as backup:
            backup.write(old)
            backup.flush()
            os.fsync(backup.fileno())
        f.seek(offset)
        require(f.write(blank) == size, 'incomplete write')
        f.flush()
        os.fsync(f.fileno())
    print('Reset registry page', page, flush=True)
    validate(path)


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('snapshot_directory', type=Path)
    repair(parser.parse_args().snapshot_directory)
