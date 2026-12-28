"""Rotate matching OSS settings on a stopped Linux host. Secrets only via stdin."""
import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

FIELDS = ('OSS_ACCESS_KEY_ID', 'OSS_ACCESS_KEY_SECRET')


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def pair(text):
    if text.lstrip().startswith('{'):
        data = json.loads(text)
        values = tuple(data.get(k.lower(), data.get(k)) for k in FIELDS)
    else:
        values = []
        for key in FIELDS:
            matches = re.findall(r'(?m)^(?:export +)?' + key + r'=([^\r\n]+)', text)
            require(len(matches) == 1, 'missing or duplicate OSS setting')
            values.append(matches[0].strip().strip("'\""))
    require(all(isinstance(x, str) and re.fullmatch('[a-zA-Z0-9]{16,64}', x) for x in values),
            'invalid OSS credential format')
    return tuple(values)


def replace_file(path, content):
    info = path.stat()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            os.fchown(f.fileno(), info.st_uid, info.st_gid)
            os.fchmod(f.fileno(), 0o600)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def rotate(root, env, expected, new=None):
    original = {env: env.read_bytes()}
    old = pair(original[env].decode())
    for p in sorted(root.glob('*/config*.json')):
        if 'example' in p.name or not p.is_file():
            continue
        content = p.read_bytes()
        if old[0].encode() not in content:
            continue
        require(pair(content.decode('utf-8-sig')) == old, 'conflicting OSS credentials')
        git = subprocess.run(['git', '-C', str(p.parent), 'ls-files', '--error-unmatch', p.name],
                             capture_output=True)
        require(git.returncode == 1, 'configuration tracked or repository unavailable')
        original[p] = content
    require(len(original) == expected + 1, 'unexpected number of matching plugins')
    for p, data in original.items():
        require(not p.is_symlink() and p.stat().st_nlink == 1 and stat.S_ISREG(p.stat().st_mode),
                'unsafe target')
        require(all(data.count(x.encode()) == 1 for x in old), 'ambiguous credential fields')
        print('matched', p.name if p == env else p.relative_to(root))
    if new is None:
        print('Preflight only. No changes.')
        return
    require(new[0] != old[0] and new[1] != old[1], 'both values must change')
    changed = []
    try:
        for p, data in original.items():
            require(p.read_bytes() == data, 'configuration changed during rotation')
            updated = data.replace(old[0].encode(), new[0].encode()).replace(old[1].encode(), new[1].encode())
            replace_file(p, updated)
            changed.append(p)
            require(pair(p.read_text(encoding='utf-8-sig')) == new, 'readback failed')
    except BaseException:
        for p in reversed(changed):
            replace_file(p, original[p])
        raise
    print('Verified files', len(changed))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('custom_nodes', type=Path)
    parser.add_argument('env_file', type=Path)
    parser.add_argument('expected_plugins', type=int)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    os.umask(0o077)
    rotate(args.custom_nodes, args.env_file, args.expected_plugins,
           pair(sys.stdin.read()) if args.apply else None)
