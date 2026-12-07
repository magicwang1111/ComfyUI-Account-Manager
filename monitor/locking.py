"""Kernel-held locks: abnormal exits release them on Windows and Linux."""
import hashlib
import os
import tempfile
from pathlib import Path

from filelock import FileLock, Timeout


class MonitorLock:
    def __init__(self, source, database):
        # Shared directory is independent of listening port and monitor directory.
        directory = Path(tempfile.gettempdir()) / 'account-manager-monitor-locks'
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink():
            raise RuntimeError('共享锁目录不能是符号链接')
        if os.name != 'nt':
            stat = directory.stat()
            if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
                raise RuntimeError('共享锁目录须由当前运行用户独占，权限为 0700')
        paths = [os.path.normcase(str(Path(source).resolve())),
                 os.path.normcase(str(Path(database).resolve()))]
        # Canonical paths handle symlinks; file identities also handle hard-link
        # aliases, which must not allow a second collector for the same source.
        for path in (source, database):
            try:
                stat = Path(path).stat()
            except FileNotFoundError:
                continue
            paths.append(f'inode:{stat.st_dev}:{stat.st_ino}')
        self.locks = []
        for key in sorted(set(paths)):
            path = directory / (hashlib.sha256(key.encode()).hexdigest() + '.lock')
            if path.is_symlink() or (path.exists() and path.stat().st_nlink > 1):
                raise RuntimeError('锁文件不能是链接')
            self.locks.append(FileLock(str(path), timeout=0))

    def __enter__(self):
        try:
            for lock in self.locks:
                lock.acquire()
        except (Timeout, OSError) as exc:
            self.__exit__(None, None, None)
            raise RuntimeError('该调度来源或监控库已有采集进程，或共享锁目录不可访问') from exc
        return self

    def __exit__(self, *_):
        for lock in reversed(self.locks):
            lock.release()
