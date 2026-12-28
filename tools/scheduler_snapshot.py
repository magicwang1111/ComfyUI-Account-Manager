"""Snapshot an offline SQLite scheduler on Linux. Keep the raw files untouched."""
import argparse
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from contextlib import closing


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def fingerprint(paths):
    return [(p.name, s.st_ino, s.st_size, s.st_mtime_ns)
            for p in paths if p.exists() for s in [p.stat()]]


def snapshot(db, folder):
    require(db.is_file() and not db.is_symlink(), 'expected a regular database')
    require(not Path(str(db) + '-journal').exists(), 'unexpected rollback journal')
    require(shutil.disk_usage(folder.parent).free > 2 * db.stat().st_size + 2**30,
            'insufficient space for raw and working copies')
    paths = [Path(str(db) + suffix) for suffix in ('-wal', '-shm', '')]
    folder.mkdir(mode=0o700)
    raw = folder / 'raw'
    raw.mkdir(mode=0o700)
    before = fingerprint(paths)
    for check in ('before', 'after'):
        result = subprocess.run(['fuser', str(db)], capture_output=True)
        require(result.returncode == 1 and not result.stderr, 'database busy or fuser failed')
        if check == 'before':
            for path in paths:
                if path.exists():
                    shutil.copy2(path, raw / path.name)
    require(before == fingerprint(paths), 'source changed during copy')
    for name, _, size, _ in before:
        require((raw / name).stat().st_size == size, 'incomplete snapshot')
        if not name.endswith('-shm'):
            shutil.copy2(raw / name, folder / name)
    with closing(sqlite3.connect(folder / db.name)) as conn:
        require(conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0,
                'working copy checkpoint failed')
    print('Snapshot complete. Inspect the working copy before use.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('new_directory', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    snapshot(args.database, args.new_directory)
