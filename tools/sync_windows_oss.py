"""Synchronize untracked Windows ComfyUI OSS settings from a trusted SSH host."""
import argparse
import ctypes
from pathlib import Path
import subprocess
import tempfile
import winreg

from rotate_shared_oss import FIELDS, pair, require, video_settings


def replace_config(path, data):
    # ReplaceFileW preserves the destination ACL.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(data)
    try:
        if not ctypes.windll.kernel32.ReplaceFileW(str(path), str(temp), None, 0, None, None):
            raise ctypes.WinError()
    finally:
        temp.unlink(missing_ok=True)


def sync(root, host, apply):
    result = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
                             host, 'test $(hostname) = comfyui-220 && cat /mnt/Comfyui-admin/oss.env'],
                            stdout=subprocess.PIPE, check=True, timeout=20)
    new = pair(result.stdout.decode())
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment', 0,
                        winreg.KEY_READ | winreg.KEY_SET_VALUE) as env:
        previous = [winreg.QueryValueEx(env, k) for k in FIELDS]
        old = tuple(x[0] for x in previous)
        paths = ['ComfyUI-Video-Preprocess/config.json',
                 'ComfyUI-Super-Resolution/config.mediakit.local.json']
        paths.extend(name + '/config.local.json' for name in (
            'ComfyUI-Wan3.0-API', 'ComfyUI-Seedance', 'Comfyui-Kling-Wrapper',
            'ComfyUI-LLM', 'ComfyUI-Subtitle'))
        plan = {}
        for i, rel in enumerate(paths):
            p = root / rel
            require(p.resolve() == p.absolute() and p.stat().st_nlink == 1, 'unsafe path')
            status = subprocess.run(['git', '-C', str(p.parent), 'ls-files', '--error-unmatch', p.name],
                                    capture_output=True)
            require(status.returncode == 1, 'tracked config or missing repository: ' + rel)
            data = p.read_bytes()
            if i == 0:
                updated = video_settings(data, new)
            else:
                current = pair(data.decode('utf-8-sig'))
                require(current in (old, new), 'independent key: ' + rel)
                require(all(data.count(k.encode()) == 1 for k in current), 'ambiguous credential')
                updated = data.replace(current[0].encode(), new[0].encode()).replace(
                    current[1].encode(), new[1].encode())
            require(pair(updated.decode('utf-8-sig')) == new, 'invalid update')
            plan[p] = data, updated
        print('Preflight OK:', len(paths), 'plugins, HKCU Environment')
        if not apply:
            return
        changed = []
        try:
            for p, (data, updated) in plan.items():
                require(p.read_bytes() == data, 'concurrent change')
                if updated != data:
                    replace_config(p, updated)
                    changed.append(p)
                require(p.read_bytes() == updated, 'readback mismatch')
            for k, (_, kind), value in zip(FIELDS, previous, new):
                winreg.SetValueEx(env, k, 0, kind, value)
            require(tuple(winreg.QueryValueEx(env, k)[0] for k in FIELDS) == new, 'registry mismatch')
        except BaseException:
            for k, (value, kind) in zip(FIELDS, previous):
                winreg.SetValueEx(env, k, 0, kind, value)
            for p in reversed(changed):
                replace_config(p, plan[p][0])
            raise
        print('Verified 7 files and HKCU, changed files:', len(changed))
        ctypes.windll.user32.SendMessageTimeoutW(0xffff, 0x1a, 0, 'Environment', 2, 2000, None)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('custom_nodes', type=Path)
    parser.add_argument('host')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    sync(args.custom_nodes.resolve(), args.host, args.apply)
