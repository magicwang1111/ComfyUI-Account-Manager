"""Coalesce advisory background scans on one host. Never grant a task lease here."""
import hashlib
import os
from pathlib import Path
import time


def scan_due(database, scope, seconds, directory=Path('/dev/shm')):
    # Only the local Linux deployment needs inter-process coordination. A missing
    # tmpfs or a lost tick costs one poll; SQLite still arbitrates every claim.
    if os.name != 'posix':
        return True
    import fcntl
    key = hashlib.sha256(os.fsencode(os.path.realpath(database)) + b'\0' + scope.encode()).hexdigest()[:32]
    path = directory / f'am-scan-{os.geteuid()}-{key}'
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if os.fstat(fd).st_uid != os.geteuid():
                return True
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            now = time.monotonic()
            try:
                if 0 <= now - float(os.read(fd, 32)) < seconds:
                    return False
            except ValueError:
                pass
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, f'{now:032.6f}'.encode('ascii'))
            return True
        finally:
            os.close(fd)
    except OSError:
        return True
