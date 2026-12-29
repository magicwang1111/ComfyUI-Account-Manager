from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
import re
import sqlite3
import stat
import sys

import pytest

from monitor import canvas_accounts as accounts
from deploy import migrate_114_workspaces as migration


def pilot(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE assigned(slot INTEGER PRIMARY KEY, uid TEXT UNIQUE, at REAL)')
        db.executemany('INSERT INTO assigned VALUES(?,?,?)', [(1,'editor:a',1),(2,'b',2),(3,'c',3)])
    path.chmod(0o600)


def test_many_concurrent_users(tmp_path):
    path = tmp_path / 'db'
    pilot(path)
    assert accounts.account('d', path)[0] == 4
    users = ['editor:a','b','c','d'] + [str(i) for i in range(60)]
    with ThreadPoolExecutor(12) as pool:
        rows = list(pool.map(lambda uid: accounts.account(uid, path), users * 2))
    assert rows[:64] == rows[64:]
    assert [s for s,t in rows[:4]] == [1,2,3,4]
    assert len(set(t for s,t in rows)) == 64
    assert all(re.fullmatch('[a-f0-9]{32}', t) for s,t in rows)
    assert all(sum(s == i for s,t in rows) == 16 for i in accounts.POOL)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT * FROM assigned ORDER BY slot').fetchall() == [(1,'editor:a',1),(2,'b',2),(3,'c',3)]
    with pytest.raises(sqlite3.DatabaseError):
        accounts.account('editor:a', path, (2,3))


def test_new_database(tmp_path):
    path = tmp_path / 'slots'
    assert accounts.account('alpha', path, (2,))[0] == accounts.account('beta', path, (2,))[0] == 2
    for uid, slots in [('',(1,)), (None,(1,)), ('test',(9,)), ('test',(True,)), ('test',())]:
        with pytest.raises(ValueError):
            accounts.account(uid, path, slots)


linux = pytest.mark.skipif(sys.platform != 'linux', reason='Linux directory descriptors and modes')


@linux
def test_backup_and_dry_run(tmp_path):
    path = tmp_path / 'slots'
    pilot(path)
    tmp_path.chmod(0o700)
    before = path.read_bytes()
    assert migration.assignments(accounts, path) == [[1,None],[2,None],[3,None]]
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]
    rows = migration.assignments(accounts, path, True, [1,2,3])
    assert rows == migration.assignments(accounts, path)
    assert rows == migration.assignments(accounts, path, True, [1,2,3])
    backups = list(tmp_path.glob('before-workspaces-*.sqlite3'))
    assert len(backups) == 2 and all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in backups)
    assert any(migration.assignments(accounts, p)[0][1] is None for p in backups)


@linux
def test_copy_and_retry(tmp_path):
    tmp_path.chmod(0o700)
    token = '1'*32
    source = tmp_path/'input'/'nested'/'data'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'hello')
    assert migration.migrate(tmp_path, None)['pending'] == 1
    assert not (tmp_path/'workspaces').exists()
    assert migration.migrate(tmp_path, token, True)['copied'] == 1
    dest = tmp_path/'workspaces'/token
    out = dest/'input'/'nested'/'data'
    assert out.read_bytes() == source.read_bytes() == b'hello'
    assert out.stat().st_ino != source.stat().st_ino
    assert (dest/'temp').is_dir() and (dest/'output').is_dir()
    for item in (tmp_path/'workspaces').rglob('*'):
        assert stat.S_IMODE(item.stat().st_mode) == (0o700 if item.is_dir() else 0o600)
    (source.parent/'more').write_bytes(b'new')
    assert migration.migrate(tmp_path, token, True) == dict(same=1, pending=0, copied=1, bytes=3)
    assert migration.migrate(tmp_path, token)['same'] == 2
    source.write_bytes(b'world')
    with pytest.raises(ValueError):
        migration.migrate(tmp_path, token, True)
    assert out.read_bytes() == b'hello'


@linux
@pytest.mark.parametrize('case', ['source', 'directory', 'hardlink', 'fifo', 'destination', 'mode', 'token'])
def test_refuse_unsafe_files(tmp_path, case):
    tmp_path.chmod(0o700)
    token = '2'*32
    source = tmp_path/'input'
    source.mkdir()
    file = source/'f'
    target = tmp_path/'outside'
    target.write_bytes(b'separate')
    if case == 'source':
        file.symlink_to(target)
    elif case == 'directory':
        file.symlink_to(tmp_path)
    elif case == 'hardlink':
        os.link(target,file)
    elif case == 'fifo':
        os.mkfifo(file)
    elif case == 'destination':
        (tmp_path/'workspaces').symlink_to(tmp_path)
    elif case == 'mode':
        (tmp_path/'workspaces').mkdir(mode=0o755)
        (tmp_path/'workspaces').chmod(0o755)
    else:
        token = '../outside'
    with pytest.raises((ValueError, OSError)):
        migration.migrate(tmp_path, token, True)
    assert target.read_bytes() == b'separate'
