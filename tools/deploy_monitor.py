"""Deploy a verified standalone monitor archive on 220; preserve source services."""
import argparse
import ast
import hashlib
import json
import re
import shlex
import shutil
import ssl
import sqlite3
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from contextlib import ExitStack, closing
from pathlib import Path

import psutil

ROOT = Path('/mnt/Comfyui-admin/monitor')
UNIT = Path('/etc/systemd/system/comfy-monitor.service')
INGRESS = Path('/etc/comfy-https/ingress.json')
SCHEDULER = Path('/mnt/ComfyUI/custom_nodes/ComfyUI-Account-Manager/scheduler.sqlite3')
PYTHON = ROOT / 'venv/bin/python'


def read_database(path):
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)
    db.execute('PRAGMA query_only=ON')
    return db


def retain_sources(stack, scheduler):
    # Short-lived source writers can otherwise delete the WAL sidecars during
    # restart. The read-only systemd service cannot recreate either pair.
    for path in (scheduler, scheduler.with_name('history.sqlite3')):
        db = stack.enter_context(closing(read_database(path)))
        db.execute('SELECT rootpage FROM sqlite_master LIMIT 1').fetchall()


def workers():
    with closing(read_database(SCHEDULER)) as db:
        result = {}
        for port, pid in db.execute('SELECT port,pid FROM scheduler_workers ORDER BY port'):
            try:
                started = psutil.Process(pid).create_time()
            except psutil.NoSuchProcess:
                started = None
            result[str(port)] = {'pid': pid, 'created_at': started}
        return result


def run(*args):
    subprocess.run(args, check=True, timeout=40)


def validate_release_assets(destination):
    required = ('monitor/static/index.html', 'monitor/static/app.js',
                'monitor/static/app.css', 'account-manager-web/administration.html',
                'account-manager-web/administration.js', 'account-manager-web/administration.css')
    missing = [name for name in required
               if not (destination / name).is_file() or not (destination / name).stat().st_size]
    if missing:
        raise ValueError('Release page assets missing or empty: ' + ', '.join(missing))


def effective_database(command, origin):
    # systemctl show resolves ExecStart overrides. Reject unresolved expansions.
    entries = re.findall(r'argv\[\]=([^;]+)', command)
    if len(entries) != 1:
        raise ValueError('Expected one effective ExecStart')
    args = shlex.split(entries[0])
    def option(name):
        values = [arg.split('=', 1)[1] if '=' in arg else args[i+1]
                  for i,arg in enumerate(args) if arg == name or arg.startswith(name+'=')]
        if len(values) != 1:
            raise ValueError('Expected one explicit '+name)
        return values[0]
    if ('--allow-insecure-http' in args or option('--host') != '127.0.0.1'
            or option('--port') != '8191' or option('--public-origin') != origin):
        raise ValueError('Install the loopback HTTPS override before deployment')
    database = option('--database')
    if not database.startswith('/') or '$' in database or '%' in database:
        raise ValueError('Expected absolute database path')
    return Path(database)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--previous', required=True)
    parser.add_argument('--archive', required=True, type=Path)
    parser.add_argument('--sha256', required=True)
    args = parser.parse_args()
    if not all(re.fullmatch(r'[0-9a-f]{7,40}', value) for value in (args.revision, args.previous)):
        raise ValueError('Invalid revision')
    if hashlib.sha256(args.archive.read_bytes()).hexdigest() != args.sha256.lower():
        raise ValueError('Archive checksum mismatch')
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from monitor.ingress import load
    origin = load(INGRESS).origin(8191)
    def effective():
        return subprocess.check_output(['systemctl','show','comfy-monitor','-p','ExecStart','--value'],text=True)
    database = effective_database(effective(), origin)
    tls = ssl.create_default_context(cafile=str(INGRESS.parent/'ca.crt'))
    run('systemctl', 'is-active', '--quiet', 'comfy-monitor')
    original = UNIT.read_bytes()
    previous = f'WorkingDirectory={ROOT}/releases/{args.previous}'.encode()
    if original.count(previous + b'\n') != 1:
        raise ValueError('Current release differs from expected previous release')
    destination = ROOT / 'releases' / args.revision
    destination.mkdir()  # A retry must first inspect the existing deployment.
    with tarfile.open(args.archive) as archive:
        for member in archive.getmembers():
            target = (destination / member.name).resolve()
            if not target.is_relative_to(destination) or not (member.isfile() or member.isdir()):
                raise ValueError('Unsafe archive member')
        archive.extractall(destination)
    validate_release_assets(destination)
    for path in (destination / 'monitor').rglob('*.py'):
        ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
    backup = ROOT / 'deployments' / (args.revision + '-' + time.strftime('%Y%m%d-%H%M%S'))
    backup.mkdir(parents=True, mode=0o700)
    (backup / 'comfy-monitor.service.before').write_bytes(original)
    before = workers()
    (backup / 'workers.before.json').write_text(json.dumps(before, indent=2))
    started = time.monotonic()
    with closing(read_database(database)) as source, closing(sqlite3.connect(backup / 'monitor.sqlite3')) as target:
        source.backup(target, pages=512)
    backup_seconds = time.monotonic() - started
    candidate = backup / 'comfy-monitor.service'
    candidate.write_bytes(original.replace(previous, f'WorkingDirectory={destination}'.encode()))
    run('systemd-analyze', 'verify', str(candidate))
    if UNIT.read_bytes() != original:
        raise RuntimeError('Unit changed during deployment')
    keepers = ExitStack()
    try:
        retain_sources(keepers, SCHEDULER)
    except Exception:
        keepers.close()
        raise
    try:
        shutil.copy2(candidate, UNIT)
        run('systemctl', 'daemon-reload')
        if effective_database(effective(), origin) != database:
            raise RuntimeError('Effective monitor database changed')
        run('systemctl', 'try-restart', 'comfy-monitor')
        activated_at = time.time()
        for attempt in range(25):
            try:
                with urllib.request.urlopen(origin+'/login', context=tls, timeout=2) as response:
                    assert response.status == 200
                with closing(read_database(database)) as db:
                    state = json.loads(db.execute('SELECT data FROM sync_state WHERE id=1').fetchone()[0])
                if state.get('last_success_at', 0) >= activated_at and not state.get('error_code'):
                    break
            except (OSError, urllib.error.URLError, sqlite3.DatabaseError):
                pass
            time.sleep(1)
        else:
            raise RuntimeError('New monitor did not become ready and synchronize')
        run('systemctl', 'is-active', '--quiet', 'comfy-monitor')
        try:
            urllib.request.urlopen(origin+'/api/jobs', context=tls, timeout=3)
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise RuntimeError('Unexpected anonymous API status') from None
        else:
            raise RuntimeError('Anonymous API unexpectedly accessible')
        after = workers()
        if after != before:
            raise RuntimeError('ComfyUI worker identities changed; inspect before accepting deployment')
    except Exception:
        shutil.copy2(backup / 'comfy-monitor.service.before', UNIT)
        run('systemctl', 'daemon-reload')
        run('systemctl', 'try-restart', 'comfy-monitor')
        raise
    finally:
        keepers.close()
    result = {'revision': args.revision, 'previous': args.previous, 'backup': str(backup),
              'backup_seconds': round(backup_seconds, 3), 'workers_unchanged': len(after),
              'sync_error': state.get('error_code'), 'last_success_at': state.get('last_success_at'),
              'anonymous_jobs_status': 401}
    (backup / 'result.json').write_text(json.dumps(result, indent=2))
    print(json.dumps(result))


if __name__ == '__main__':
    main()
