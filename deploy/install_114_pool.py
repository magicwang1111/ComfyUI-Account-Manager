"""Build the 114 ComfyUI pool from a pinned release. Only the trial uses private network namespaces."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess as sp
import tempfile
import time
from contextlib import closing

BASE = Path('/opt/am114-pool')
CORE = Path('/opt/am114-canvas/core')
ETC = Path('/etc/systemd/system')
RUN = Path('/run/systemd/system')
PORTS = tuple(range(8180, 8188))
PROVIDERS = 'llm wan seedance kling gpt banana dream'.split()
MODULES = ('business_nodes canvas_114 canvas_events canvas_media canvas_workspace native_media pool_home pool_media pool_worker pool_calls pool_checkpoint '
           'provider_client provider_faults provider_fields provider_methods provider_video provider_wire provider_worker').split()
PIN = 'cba888018d4538e87f7bd5ba6884ae8740f1fc1624550f27ef49a3dcb6072336'


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(*args, **kwargs):
    return sp.check_output(args, text=True, timeout=180, **kwargs).strip()


def system(*args):
    return run('systemctl', *args)


def write(path, data, mode=0o644):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data.encode() if isinstance(data, str) else data)
        os.fchmod(out.fileno(), mode)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def entry(source):
    marker = '    event_loop, prompt_server, start_all_func = start_comfyui()\n'
    require(source.count(marker) == 1, 'Unknown ComfyUI bootstrap')
    before = '    from am_pool import executor_compat\n    executor_compat.install()\n'
    return source.replace(marker, before + marker + '    import pool_worker\n    pool_worker.install(prompt_server, args)\n')


def prepare(release):
    def materialize(path, data):
        require(path.resolve()==path,'Invalid derived release path')
        if path.exists():
            require(path.read_bytes()==data,'Derived release is immutable: '+path.name)
        else:
            with path.open('xb') as out:
                out.write(data)

    # All components, including the derived entry point, are private to this immutable revision.
    source = (CORE/'main.py').read_bytes()
    require(hashlib.sha256(source).hexdigest() == PIN, 'Review updated core before deploying')
    for group in ('worker','dispatcher'):
        (release/group).mkdir(exist_ok=True)
    bridge = release/'worker/am_pool'
    bridge.mkdir(exist_ok=True)
    materialize(bridge/'__init__.py', b'')
    for name in ('checkpoint.py','executor_compat.py'):
        materialize(bridge/name, (release/'utils'/name).read_bytes())
    for name in MODULES:
        materialize(release/'worker'/(name+'.py'), (release/'deploy'/(name+'.py')).read_bytes())
    for name in ('deploy/pool_dispatch.py','utils/scheduler_store.py'):
        materialize(release/'dispatcher'/Path(name).name, (release/name).read_bytes())
    materialize(release/'main.py', entry(source.decode()).encode())


def worker_name(port, trial):
    return ('am114-pool-test-' if trial else 'comfyui@')+str(port)+'.service'


def dispatch_name(trial):
    return 'am114-dispatch-test' if trial else 'am114-dispatch'


def worker_unit(release, port, trial, gateway, dispatcher):
    require(port in PORTS, 'Unexpected port')
    slot = port - 8179
    user = 'amcanvas'+str(9 if trial else slot)
    state = ('am114-pool-test-' if trial else 'am114-canvas-') + str(slot)
    scope = 'am114-check' if trial else 'am114-providers'
    clients = 'am114-c-clients' if trial else 'am114-p-clients'
    sockets = ' '.join(f'{scope}-{key}.socket' for key in PROVIDERS)
    home = '/var/lib/'+state
    return f'''[Unit]
Description=114 ComfyUI server {port} with private workspace {slot}
Wants={sockets}
After={sockets}
StartLimitIntervalSec=180
StartLimitBurst=3
[Service]
User={user}
Group={user}
SupplementaryGroups={clients}
RootDirectory={release}/root-{state}
MountAPIVFS=yes
BindReadOnlyPaths=/usr/lib /usr/lib64 /etc/ld.so.cache /etc/mime.types {CORE}:/ComfyUI /opt/am114-canvas/runtime:/runtime
BindReadOnlyPaths={release}/main.py:/ComfyUI/main.py {release}/worker:/pool /run/{scope}
BindReadOnlyPaths=/opt/am114-business/plugins:/ComfyUI/custom_nodes /opt/am114-business/deps/worker-deps:/opt/am-lab-deps /opt/am114-business/deps/triton-deps:/opt/am-triton
BindReadOnlyPaths=/opt/am114-business/bin/ffmpeg:/usr/bin/ffmpeg /opt/am114-business/bin/ffprobe:/usr/bin/ffprobe
TemporaryFileSystem=/ComfyUI/models:mode=1777,size=32M
WorkingDirectory=/ComfyUI
StateDirectory={state}
StateDirectoryMode=0700
RuntimeDirectory={state}
RuntimeDirectoryMode=0700
Environment=HOME={home} PATH=/runtime/bin:/usr/bin PYTHONPATH=/pool:/ComfyUI:/opt/am-lab-deps:/opt/am-triton LANG=C.UTF-8
Environment=CANVAS_GATEWAY_UID={gateway} AM114_DISPATCH_UID={dispatcher} AM114_BUSINESS=1 AM114_SHARED=1 AM114_MEDIA=1 IMAGEIO_FFMPEG_EXE=/usr/bin/ffmpeg
Environment=AM114_ACCEPTANCE={int(trial)} AM114_PROVIDERS={','.join(PROVIDERS)}
Environment=HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 TRANSFORMERS_OFFLINE=1 PIP_NO_INDEX=1 OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2 MKL_NUM_THREADS=2
ExecStart=/runtime/bin/python -B -s /ComfyUI/main.py --cpu --listen 127.0.0.1 --port {port} --max-concurrent-workflows 1 --cache-none --disable-assets --disable-partner-nodes --disable-auto-launch --disable-metadata --offline --input-directory {home}/input --output-directory {home}/output --user-directory {home}/user --temp-directory /tmp --database-url sqlite:///{home}/canvas.db --max-upload-size 257 --dont-print-server
Restart=on-failure
RestartSec=10
TimeoutStopSec=40
PrivateNetwork={'yes' if trial else 'no'}
IPAddressDeny=any
IPAddressAllow=127.0.0.0/8
SocketBindDeny=any
SocketBindAllow=ipv4:tcp:{port}
RestrictAddressFamilies=AF_UNIX AF_INET
ProtectSystem=strict
ProtectHome=tmpfs
PrivateTmp=yes
PrivateDevices=yes
PrivateIPC=yes
ProtectProc=invisible
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
NoNewPrivileges=yes
CapabilityBoundingSet=
RestrictSUIDSGID=yes
RestrictNamespaces=yes
LockPersonality=yes
UMask=0077
MemoryMax=2600M
CPUQuota=150%
TasksMax=175
LimitCORE=0
StandardError={'journal' if trial else 'null'}
[Install]
WantedBy=multi-user.target
'''


def dispatch_unit(release, trial):
    state = dispatch_name(trial)
    jobs = '/var/lib/'+state if trial else '/var/lib/am114-jobs'
    writable = 'StateDirectory='+state if trial else 'ReadWritePaths='+jobs
    workers = ' '.join(worker_name(p,trial) for p in PORTS)
    return f'''[Unit]
Description=114 local queue for ComfyUI 8180-8187
Wants={workers}
After={workers}
[Service]
User=comfy114
Group=comfy114
RuntimeDirectory={state}
RuntimeDirectoryMode=0700
{writable}
StateDirectoryMode=0700
Environment=PYTHONPATH=/opt/am114-policy/deps AM114_JOBS={jobs} AM114_ACCEPTANCE={int(trial)}
ExecStart=/usr/bin/python3 -B -s {release}/dispatcher/pool_dispatch.py
Restart=on-failure
RestartSec=4
PrivateNetwork=yes
PrivateTmp=yes
PrivateDevices=yes
RestrictAddressFamilies=AF_UNIX
ProtectSystem=strict
ProtectHome=tmpfs
InaccessiblePaths=/var/lib/am114-monitor /etc/am114-monitor /etc/comfy114-tls
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
NoNewPrivileges=yes
CapabilityBoundingSet=
UMask=0077
MemoryMax=512M
LimitCORE=0
[Install]
WantedBy=multi-user.target
'''


def units(release, trial):
    import pwd
    gateway = pwd.getpwnam('am114mon').pw_uid
    dispatcher = pwd.getpwnam('comfy114').pw_uid
    result = {}
    for port in PORTS:
        text = worker_unit(release, port, trial, gateway, dispatcher)
        field = lambda key: re.search('^'+key+'=(.+)$', text, re.M)[1]
        user, state, root = field('User'), field('StateDirectory'), Path(field('RootDirectory'))
        for directory in 'etc home usr/bin usr/lib usr/lib64 root ComfyUI pool runtime run var/lib proc dev sys tmp var/tmp opt'.split():
            (root/directory).mkdir(parents=True, exist_ok=True)
        for name in ('bin', 'lib', 'lib64'):
            if not (root/name).exists():
                (root/name).symlink_to('usr/'+name)
        for db in ('passwd', 'group'):
            write(root/'etc'/db, run('getent',db,user)+'\n')
        write(root/'usr/bin/setfacl', Path('/usr/bin/setfacl').read_bytes(), 0o755)
        for suffix in ('', 'input', 'user', 'output'):
            path = Path('/var/lib')/state/suffix
            if not path.exists() and trial:
                path.mkdir(mode=0o700)
                shutil.chown(path,user,user)
            require(path.is_dir() and path.resolve()==path and path.owner()==user, 'Invalid workspace '+str(path))
        result[worker_name(port,trial)] = text
    result[dispatch_name(trial)+'.service'] = dispatch_unit(release, trial)
    return result


def wait_ready(trial, timeout=100):
    name = dispatch_name(trial)
    db = Path('/var/lib')/(name if trial else 'am114-jobs')/'scheduler.sqlite3'
    end = time.monotonic() + timeout
    while time.monotonic()<end:
        if (Path('/run')/name/'queue.sock').is_socket() and db.is_file():
            with closing(sqlite3.connect('file:'+str(db)+'?mode=ro', uri=True)) as conn:
                actual = dict(conn.execute('SELECT port,pid FROM scheduler_workers WHERE last_heartbeat>?',(time.time()-9,)))
            if set(actual)==set(PORTS) and all(str(actual[p])==system('show',worker_name(p,trial),'-p','MainPID','--value') for p in PORTS):
                print(json.dumps({'trial':trial, 'ports':actual}), flush=True)
                return actual
        time.sleep(1)
    raise TimeoutError('Eight verified ComfyUI heartbeats required')


def trial_install(release):
    prepare(release)
    configs = units(release, True)
    for name, text in configs.items():
        write(RUN/name,text)
    system('daemon-reload')
    system('restart', *configs)
    wait_ready(True)


def trial_stop():
    names = [dispatch_name(True)+'.service', *(worker_name(p,True) for p in PORTS)]
    existing = [name for name in names if (RUN/name).is_file()]
    if existing:
        system('stop', *existing)
        for name in existing:
            (RUN/name).unlink()
        system('daemon-reload')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('trial','stop-trial','status','preflight'))
    args = parser.parse_args()
    release = Path(__file__).resolve().parents[1]
    require(os.getuid()==0 and release.parent==BASE/'releases' and re.fullmatch('[0-9a-f]{40}',release.name), 'Wrong release location')
    os.umask(0o022)
    with open('/run/am114-pool-update.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if args.action=='preflight':
            import sys
            sys.path.insert(0,str(release/'deploy'))
            from handover_114_pool import handover
            handover(release,sys.modules[__name__])
        elif args.action=='trial':
            trial_install(release)
        elif args.action=='stop-trial':
            trial_stop()
        else:
            wait_ready(False,10)


if __name__=='__main__':
    main()
