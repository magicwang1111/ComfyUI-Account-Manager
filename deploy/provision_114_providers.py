"""Linux root-only, host-local installation of the approved 114 provider files.

Run a root-owned copy using /usr/bin/python3 -I ... --check, --install or
--rotate. Check inspects source metadata only. Install refuses to overwrite.
Rotation swaps the complete set atomically, then removes the previous set.
Stop writers during rotation. Restart only the dedicated provider consumers
using systemd LoadCredential afterwards. Never mount this tree on a canvas.
No JSON parsing, credential arguments, environment overrides or network I/O.
"""
import argparse
from contextlib import contextmanager, ExitStack
import ctypes
import fcntl
import os
import pwd
import secrets
import stat
import sys

SOURCE = '/home/ubuntu/work/ComfyUI/custom_nodes'
DESTINATION = '/etc/am114-provider'
STANDARD = (
    'ComfyUI-GPT-image', 'ComfyUI-Happyhorse-Wrapper', 'ComfyUI-LLM',
    'ComfyUI-Nanobanana', 'ComfyUI-Qwen-Image-Api', 'ComfyUI-Seedance',
    'ComfyUI-Seedream', 'ComfyUI-Subtitle', 'ComfyUI-Super-Resolution',
    'ComfyUI-TTS', 'ComfyUI-Wan3.0-API', 'Comfyui-Kling-Wrapper',
)
FILES = {plugin: ('config.local.json',) for plugin in STANDARD}
FILES['ComfyUI-Super-Resolution'] += ('config.mediakit.local.json', 'config.tencent.local.json')
FILES['ComfyUI-MiniMax-H3-API'] = ('local.json',)
COUNT = sum(map(len, FILES.values()))
MAX_SIZE = 1 << 20
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def require(condition):
    if not condition:
        raise ValueError('unsafe provider file or directory')


def private(meta, mode):
    require(meta.st_uid == meta.st_gid == 0 and stat.S_IMODE(meta.st_mode) == mode)


@contextmanager
def directory(path, *, parent=None, create=False, protected=False):
    parts = path.split('/')
    if parent is None:
        require(parts.pop(0) == '')
    else:
        require(len(parts) == 1)
    with ExitStack() as stack:
        if parent is None:
            parent = os.open('/', DIR_FLAGS)
            stack.callback(os.close, parent)
        for i, part in enumerate(parts):
            require(part not in ('', '.', '..'))
            if create and i == len(parts)-1:
                os.mkdir(part, 0o700, dir_fd=parent)
            parent = os.open(part, DIR_FLAGS, dir_fd=parent)
            stack.callback(os.close, parent)
        if protected:
            private(os.fstat(parent), 0o700)
        yield parent


def verify(meta, owner):
    require(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and 0 < meta.st_size <= MAX_SIZE)
    require(meta.st_uid in (owner, 0) and not meta.st_mode & 0o002)


def signature(meta):
    return meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns


def sources(stack, owner):
    root = stack.enter_context(directory(SOURCE))
    opened = {}
    for plugin, names in FILES.items():
        folder = stack.enter_context(directory(plugin, parent=root))
        for name in names:
            # Inspect before opening for reads. Never open an untrusted device or FIFO.
            handle = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=folder)
            stack.callback(os.close, handle)
            meta = os.fstat(handle)
            verify(meta, owner)
            opened[plugin, name] = (handle, meta)
    return opened


def transfer(handle, meta, folder, name):
    with ExitStack() as stack:
        src = os.open(f'/proc/self/fd/{handle}', os.O_RDONLY)
        stack.callback(os.close, src)
        dst = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=folder)
        stack.callback(os.close, dst)
        private(os.fstat(dst), 0o600)
        offset = 0
        while offset < meta.st_size:
            size = os.sendfile(dst, src, offset, meta.st_size - offset)
            require(size > 0)
            offset += size
        os.fsync(dst)
        require(os.fstat(dst).st_size == meta.st_size)


def verify_tree(root):
    require(set(os.listdir(root)) == set(FILES))
    for plugin, names in FILES.items():
        with directory(plugin, parent=root, protected=True) as folder:
            require(set(os.listdir(folder)) == set(names))
            for name in names:
                meta = os.stat(name, dir_fd=folder, follow_symlinks=False)
                verify(meta, 0)
                private(meta, 0o600)


def discard(parent, stage):
    # Only remove approved names in the private staging directory, never recurse.
    with directory(stage, parent=parent, protected=True) as root:
        for plugin in os.listdir(root):
            require(plugin in FILES)
            with directory(plugin, parent=root, protected=True) as folder:
                for name in os.listdir(folder):
                    require(name in FILES[plugin])
                    os.unlink(name, dir_fd=folder)
            os.rmdir(plugin, dir_fd=root)
    os.rmdir(stage, dir_fd=parent)


def publish(parent, opened, rotate):
    fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
    require(not any(p.startswith('.staging-') for p in os.listdir(parent)))
    require(('configs' in os.listdir(parent)) == rotate)
    if rotate:
        with directory('configs', parent=parent, protected=True) as old:
            verify_tree(old)
    stage = '.staging-' + secrets.token_hex(12)
    os.mkdir(stage, 0o700, dir_fd=parent)
    pending = True
    try:
        with directory(stage, parent=parent, protected=True) as root:
            for plugin, names in FILES.items():
                with directory(plugin, parent=root, create=True, protected=True) as folder:
                    for name in names:
                        transfer(*opened[plugin, name], folder, name)
                    os.fsync(folder)
            verify_tree(root)
            os.fsync(root)
        for handle, meta in opened.values():
            require(signature(os.fstat(handle)) == signature(meta))
        # Linux renameat2: RENAME_EXCHANGE for rotation, RENAME_NOREPLACE for install.
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        if rename(parent, stage.encode('ascii'), parent, b'configs', 2 if rotate else 1):
            raise OSError(ctypes.get_errno(), 'publish failed')
        pending = rotate
        os.fsync(parent)
    finally:
        if pending:
            discard(parent, stage)
            os.fsync(parent)


def provision(action, owner):
    require(action in ('check', 'install', 'rotate'))
    require(os.geteuid() == os.getegid() == 0)
    with ExitStack() as stack:
        opened = sources(stack, owner)
        if action == 'check':
            return
        try:
            parent = stack.enter_context(directory(DESTINATION, protected=True))
        except FileNotFoundError:
            if action != 'install':
                raise
            parent = stack.enter_context(directory(DESTINATION, create=True, protected=True))
        publish(parent, opened, action == 'rotate')


def main():
    parser = argparse.ArgumentParser(description='114 provider configuration custody')
    group = parser.add_mutually_exclusive_group(required=True)
    for action in ('check', 'install', 'rotate'):
        group.add_argument('--' + action, dest='action', action='store_const', const=action)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        provision(args.action, pwd.getpwnam('ubuntu').pw_uid)
    except (OSError, ValueError, AttributeError, KeyError):
        print('114 provider operation failed. Check source metadata and private installation state.', file=sys.stderr)
        return 1
    print(f'114 provider {args.action}: {COUNT} files. No provider connection or content validation performed.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
