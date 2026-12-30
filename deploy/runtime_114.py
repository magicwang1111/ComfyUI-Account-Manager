"""Read-only 114 deployment fingerprints. No credentials, task rows or service arguments are exported."""
import hashlib
import json
import time
from pathlib import Path
import re
import sqlite3
import subprocess
from contextlib import closing

PORTS = range(8180, 8188)
JOBS = Path('/var/lib/am114-jobs/scheduler.sqlite3')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def show(unit, key):
    return subprocess.check_output(['systemctl', 'show', unit, '-p', key, '--value'],
                                   text=True, timeout=10).strip()


def tree(folder, extensions=('.py',)):
    result = {p.relative_to(folder).as_posix(): sha(p) for p in folder.rglob('*')
              if p.suffix in extensions and p.is_file() and '.git' not in p.parts}
    if not result:
        raise ValueError('Empty component: '+folder.name)
    return result


def worker(port):
    unit = f'comfyui@{port}.service'
    pid = int(show(unit, 'MainPID'))
    if not pid or show(unit, 'ActiveState') != 'active':
        raise ValueError(f'Inactive worker {port}')
    sources = [v.split(':')[0] for v in show(unit, 'BindReadOnlyPaths').split()
               if v.split(':')[1:2] == ['/pool']]
    source, = sources
    if not re.fullmatch('/opt/am114-(?:native-[a-f0-9]+|pool/releases/[a-f0-9]{40})/worker', source):
        raise ValueError('Unknown worker mount')
    proc = Path(f'/proc/{pid}')
    root = proc/'root'
    mount = root/'pool'
    if not mount.samefile(source) or Path(source).resolve() != Path(source):
        raise ValueError('Runtime/config mount mismatch')
    files = tree(mount)
    # /proc/stat btime rounds down to a whole second. A freshly installed file can
    # otherwise look newer than the service that was started just after installation.
    started = int(show(unit,'ExecMainStartTimestampMonotonic'))/1e6 + time.time()-time.monotonic()
    changed = [name for name in files if (mount/name).stat().st_ctime >= started-.01]
    normalized = {name:hashlib.sha256((mount/name).read_bytes().replace(b'\r\n',b'\n')).hexdigest()
                  for name in files}
    if int(show(unit,'MainPID')) != pid:
        raise ValueError('Worker changed during inspection')
    return dict(pid=pid, source=source, files=files, normalized=normalized, newer=sorted(changed),
                bootstrap=sha(root/'ComfyUI/main.py'), unit=sha(Path(show(unit,'FragmentPath'))))


def shared():
    core = Path('/opt/am114-canvas/core')
    plugins = Path('/opt/am114-business/plugins')
    providers = Path('/opt/am114-providers')
    runtime = Path('/opt/am114-canvas/runtime')
    monitor = Path('/opt/am114-monitor')
    pid = int(show('am114-dispatch','MainPID'))
    entry, = [Path(s.decode()) for s in Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
              if s.endswith(b'/pool_dispatch.py')]
    with closing(sqlite3.connect(JOBS.as_uri()+'?mode=ro',uri=True)) as db:
        schema = fingerprint(db.execute('select name,sql from sqlite_master order by name').fetchall())
    return dict(core=fingerprint(tree(core)), folder_paths_sha256=sha(core/'folder_paths.py'),
                python=sha(runtime/'bin/python'), schema=schema,
                dependencies=fingerprint({str(p):sha(p) for base in [runtime/'lib', Path('/opt/am114-business/deps')]
                                          for p in base.rglob('*.dist-info/METADATA')}),
                plugins={d.name:fingerprint(tree(d,('.py','.js','.wasm'))) for d in plugins.iterdir() if d.is_dir()},
                providers={d.name:{p.name:sha(p) for p in d.glob('*.py')} for d in providers.glob('root-*')},
                dispatcher=tree(entry.parent), gateway=fingerprint(tree(monitor/'monitor',('.py','.js','.wasm'))),
                frontend=fingerprint(tree(monitor/'web',('.js','.mjs','.wasm','.tflite'))),
                services={unit:sha(Path(show(unit,'FragmentPath'))) for unit in ('am114-dispatch','am114-staff')})


def inventory():
    return dict(workers={str(p):worker(p) for p in PORTS}, shared=shared())


if __name__ == '__main__':
    print(json.dumps(inventory(),sort_keys=True))
