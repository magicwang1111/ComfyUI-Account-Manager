"""Run sudo /usr/bin/python3 -IB migrate_114_workspaces.py [--apply].

Install monitor/canvas_accounts.py under /opt/am114-monitor first. By default
only inspect the old assignments and count files. Stop am114-staff and the
assigned canvases before applying. Keep them stopped on any failure, correct
the cause and rerun. Existing files must match byte for byte. The original
input/output trees are retained. No account names or tokens are logged.
"""
import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile


def require(ok):
    if not ok:
        raise ValueError('Workspace migration check failed')


def owned(meta, directory, private=True):
    require(meta.st_uid == os.geteuid() and meta.st_gid == os.getegid())
    require(stat.S_ISDIR(meta.st_mode) if directory else stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1)
    if private:
        require(stat.S_IMODE(meta.st_mode) == (0o700 if directory else 0o600))


def assignments(accounts, path, apply=False, expected=None):
    owned(path.parent.lstat(), True)
    owned(path.lstat(), False)
    uri = path.as_uri() + ('?mode=rw' if apply else '?mode=ro')
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        require(db.execute('PRAGMA quick_check').fetchall() == [('ok',)])
        old = accounts.legacy(db)
        require(old and len(set(old.values())) == len(old))
        if apply:
            require(sorted(old.values()) == expected)
            # Use a separate read connection: backup on the writer would wait on itself.
            fd, backup = tempfile.mkstemp(dir=path.parent, prefix='before-workspaces-', suffix='.sqlite3')
            os.close(fd)
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as src, \
                    closing(sqlite3.connect(backup)) as dst:
                src.backup(dst)
                require(dst.execute('PRAGMA quick_check').fetchall() == [('ok',)] and accounts.legacy(dst) == old)
            db.execute(accounts.SCHEMA)
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workspaces'").fetchone()
        result = []
        for uid, slot in old.items():
            row = None
            if apply:
                row = accounts.allocate(db, uid, accounts.POOL, old)
            elif exists:
                row = db.execute('SELECT slot,token FROM workspaces WHERE uid=?', (uid,)).fetchone()
            if row:
                accounts.validate(*row)
                require(row[0] == slot)
            result.append([slot, row[1] if row else None])
        return result


@contextmanager
def folder(parent, name, create=False, private=True):
    if parent is None and not os.path.isabs(name):
        require(not create)
        yield None
        return
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    except FileNotFoundError:
        if create or parent is None:
            raise
        yield None
        return
    try:
        owned(os.fstat(fd), True, private)
        yield fd
    finally:
        os.close(fd)


def regular(parent, name, private):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    file = os.fdopen(os.open(name, flags, dir_fd=parent), 'rb')
    try:
        owned(os.fstat(file.fileno()), False, private)
    except Exception:
        file.close()
        raise
    return file


def publish(source, target, name):
    tmp = '.migrate-' + secrets.token_hex(16)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=target)
    try:
        with os.fdopen(fd, 'wb') as out:
            owned(os.fstat(fd), False)
            shutil.copyfileobj(source, out, 1 << 20)
            out.flush()
            os.fsync(fd)
        os.link(tmp, name, src_dir_fd=target, dst_dir_fd=target, follow_symlinks=False)
    finally:
        os.unlink(tmp, dir_fd=target)
    os.fsync(target)


def tree(src, dst, apply, counts):
    if src is None:
        return
    for name in os.listdir(src):
        info = os.stat(name, dir_fd=src, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            with folder(src, name, private=False) as child, folder(dst, name, apply) as out:
                require(child is not None)
                tree(child, out, apply, counts)
            continue
        owned(info, False, private=False)
        with regular(src, name, False) as source:
            try:
                existing = regular(dst, name, True) if dst is not None else None
            except FileNotFoundError:
                existing = None
            if existing is not None:
                with existing:
                    while True:
                        block = source.read(1 << 20)
                        require(block == existing.read(1 << 20))
                        if not block:
                            break
                counts['same'] += 1
            else:
                if apply:
                    publish(source, dst, name)
                counts['copied' if apply else 'pending'] += 1
                counts['bytes'] += info.st_size


def migrate(root, token, apply=False):
    counts = dict(same=0, copied=0, pending=0, bytes=0)
    require((not apply and token is None) or (isinstance(token, str) and re.fullmatch('[0-9a-f]{32}', token)))
    with folder(None, root) as base, folder(base, 'workspaces', apply) as spaces, \
            folder(spaces if token else None, token or 'pending', apply) as dest:
        with folder(dest, 'temp', apply):
            pass
        for name in ('input', 'output'):
            with folder(base, name, private=False) as src, folder(dest, name, apply) as dst:
                tree(src, dst, apply, counts)
    return counts


def as_user(user, func, *args):
    """Drop all privileges before accessing any service-owned data."""
    import pwd
    import grp
    identity = pwd.getpwnam(user)
    require(identity.pw_uid > 0 and identity.pw_gid > 0 and grp.getgrgid(identity.pw_gid).gr_name == user)
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.close(read)
            os.setgroups([])
            os.setgid(identity.pw_gid)
            os.setuid(identity.pw_uid)
            os.umask(0o077)
            output = json.dumps(func(*args)).encode('ascii')
            require(len(output) < 2048 and os.write(write, output) == len(output))
        except BaseException:
            os._exit(1)
        os._exit(0)
    os.close(write)
    with os.fdopen(read, 'rb') as pipe:
        raw = pipe.read(2048)
    require(os.waitpid(pid, 0)[1] == 0)
    return json.loads(raw)


def database(apply=False, expected=None):
    sys.path.insert(0, '/opt/am114-monitor')
    from monitor import canvas_accounts as accounts
    return assignments(accounts, accounts.SLOTS, apply, expected)


def stopped(unit):
    state = subprocess.check_output(['/usr/bin/systemctl', 'show', '-p', 'ActiveState', '--value', unit])
    require(state.strip() == b'inactive')


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument('--apply', action='store_true')
    apply = args.parse_args().apply
    require(os.geteuid() == 0)
    if apply:
        stopped('am114-staff.service')
    rows = as_user('am114mon', database)
    slots = [s for s, _ in rows]
    require(slots and all(type(s) is int and 1 <= s <= 8 for s in slots) and sorted(set(slots)) == slots)
    if apply:
        for slot in slots:
            stopped(f'am114-canvas@{slot}.service')
        rows = as_user('am114mon', database, True, slots)
        require([s for s, _ in rows] == slots)
    for slot, token in rows:
        print(f'Checking slot {slot}', flush=True)
        stats = as_user(f'amcanvas{slot}', migrate, Path(f'/var/lib/am114-canvas-{slot}'), token, apply)
        print(' '.join(f'{name}={int(stats[name])}' for name in ('same', 'pending', 'copied', 'bytes')), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception:
        sys.exit('Migration stopped. Check service state, ownership, private modes, links and file conflicts.')
