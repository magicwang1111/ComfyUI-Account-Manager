"""Drained in-place release of an existing 114 pool. No core, provider or credential changes."""
import fcntl
import sys
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess as sp
import tempfile

if __name__ == '__main__':
    release_path = Path(sys.argv[1])
    if (release_path.resolve()!=release_path or release_path.parent!=Path('/opt/am114-pool/releases')
            or not re.fullmatch('[0-9a-f]{40}',release_path.name) or release_path.stat().st_uid!=0 or os.getuid()!=0):
        raise RuntimeError('Invalid release root')
    sys.path.insert(0,str(release_path/'deploy'))
    from handover_114_pool import APP, INDEX, JOBS, backup, query
else:
    from .handover_114_pool import APP, INDEX, JOBS, backup, query

# Reviewed pre-bridge files from de3005a and the independent 77da3f3 resource monitor.
BASELINE = {
    'canvas_extensions.py':'b9779ba3c476d769c40b354dbfea1daa7b2babe7284d35c74402f067e46d9e80',
    'canvas_media.py':'b4d38668a17382314d8ed52d05cf989b3d8add073b8c8d155c98f890e9de6c08',
    'canvas_114.py':'fdbdd18ff96898ce17067875a9a8078e56a52d985d5095689878c476152f6c40',
    'staff_114.py':'bb1e8523c87cecd4eb354cb523938e58b3c3324e853a08dd5a64b24fe3d2a103',
    'static/app.js':'31f260afef1034bdde0eeb09287f67682f7da7f437585b3a138a1dd1aa401517',
}
WEB = APP.parent/'web'
TRIAL = Path('/var/lib/am114-dispatch-test/scheduler.sqlite3')
ACTIVE = "status IN ('queued','waiting','running')"


def digest(path):
    raw = path.read_bytes()
    if path.suffix not in ('.wasm','.tflite'):
        raw = raw.replace(b'\r\n',b'\n')
    return hashlib.sha256(raw).hexdigest()


def trial_verified(kit, release):
    kit.wait_ready(True, 15)
    pid = int(kit.system('show','am114-dispatch-test','-p','MainPID','--value'))
    main = next(Path(x.decode()) for x in Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0') if x.endswith(b'/pool_dispatch.py'))
    trial = main.parents[1]
    kit.require(trial.parent == kit.BASE/'releases', 'Unexpected trial location')
    for name in ['main.py','dispatcher/scheduler_store.py','dispatcher/pool_dispatch.py',
                 'worker/am_pool/executor_compat.py','worker/am_pool/checkpoint.py',
                 *(f'worker/{m}.py' for m in kit.MODULES)]:
        kit.require((trial/name).read_bytes()==(release/name).read_bytes(), 'Trial differs: '+name)
    kit.require(not query(TRIAL,'SELECT 1 FROM scheduler_jobs WHERE '+ACTIVE+' LIMIT 1'), 'Test in progress')
    kit.require(query(TRIAL,"SELECT count(distinct worker_port),max(wait_round) FROM scheduler_jobs "
                            "WHERE status='completed' AND wait_round>0")[0][0]==8, 'Missing resumed port coverage')
    kit.require(query(TRIAL,"SELECT 1 FROM scheduler_jobs WHERE status='completed' AND wait_round>=2 LIMIT 1"),
                'Missing multi-round test')
    print('Verified trial',trial.name,flush=True)


def idle(kit):
    require, system = kit.require, kit.system
    require(not query(INDEX,'SELECT 1 FROM canvas_pending LIMIT 1'), 'Unconfirmed intake')
    require(not query(INDEX,'SELECT 1 FROM jobs WHERE '+ACTIVE+' LIMIT 1'), 'Monitor has active jobs')
    require(not query(JOBS/'scheduler.sqlite3','SELECT 1 FROM scheduler_jobs WHERE '+ACTIVE+' LIMIT 1'), 'Jobs in flight')
    require(not query(JOBS/'scheduler.sqlite3','SELECT 1 FROM scheduler_workers WHERE active_prompt_id IS NOT NULL'), 'Active worker')
    require(not query(JOBS/'scheduler.sqlite3','SELECT 1 FROM scheduler_draining_workers LIMIT 1'), 'Maintenance active')
    for i in range(1,9):
        path = Path('/var/lib/am114-canvas-'+str(i))
        require(not (path/'executions/current.json').exists(),'Pending execution handoff')
        require(not query(path/'pending.sqlite3','SELECT 1 FROM pending WHERE item IS NOT NULL LIMIT 1'),'Pending delivery')
        stats = kit.run('runuser','-u','am114mon','--','curl','--max-time','5','--noproxy','*','-fsS',
                        '--unix-socket',f'/run/am114-canvas-{i}/editor.sock','http://localhost/api/prompt')
        require(json.loads(stats)['exec_info']['queue_remaining']==0, 'Canvas busy')
    for key in kit.PROVIDERS:
        unit = 'am114-providers-'+key
        state = system('show',unit,'-p','ActiveState','--value')
        require(state=='inactive' or (state=='active' and system('show',unit,'-p','TasksCurrent','--value')=='1'),
                'Supplier busy: '+key)


def manifest(release):
    assets = runpy.run_path(str(release/'monitor/canvas_extensions.py'))['ASSETS']
    return {name:digest(release/'web'/name) for name in assets}


def verify_live(kit, current, release, configs):
    for path, new in configs.items():
        kit.require(path.is_file() and path.resolve()==path and path.owner()=='root' and
                    path.read_text()==new.replace(str(release),str(current)), 'Changed unit: '+path.name)
    for name,sha in BASELINE.items():
        path = APP/name
        old = current/'monitor'/name
        accepted = {sha,digest(release/'monitor'/name)}
        if old.is_file():
            accepted.add(digest(old))
        kit.require(path.resolve()==path and path.owner()=='root' and digest(path) in accepted, 'Portal drift: '+name)
    kit.require(WEB.resolve()==WEB, 'Unexpected web location')
    if WEB.exists():
        kit.require((current/'web').is_dir() and WEB.owner()=='root', 'Unmanaged asset directory')
        installed = {p.relative_to(WEB).as_posix():digest(p) for p in WEB.rglob('*') if p.is_file()}
        kit.require(installed==manifest(current), 'Unexpected employee assets')
    for key in ('llm','wan','seedance','kling'):
        for name in ('provider_wire','provider_methods','provider_fields','provider_video','provider_faults'):
            src = 'deploy/'+name+'.py'
            live = Path('/opt/am114-providers/root-'+key)/Path(src).name
            # The old and new RPC codecs must agree. The newer duration error code
            # and validation helpers are additive and don't alter the protocol.
            expected = {digest(release/src)}
            if name in ('provider_faults','provider_methods'):
                expected.add(digest(current/src))
            kit.require(digest(live) in expected, 'Supplier protocol drift: '+key+'/'+name)
    for name in ('source.py','pool_gateway.py'):
        kit.require(digest(APP/name)==digest(release/'monitor'/name),'Gateway changed: '+name)


def update(release, kit, apply=False):
    system, require = kit.system, kit.require
    scheduler, gateway = 'am114-dispatch.service','am114-staff.service'
    workers = [kit.worker_name(p,False) for p in kit.PORTS]
    current = Path(system('show',workers[0],'-p','RootDirectory','--value')).parent
    require(current.parent==kit.BASE/'releases' and re.fullmatch('[a-f0-9]{40}',current.name)
            and current.resolve()==current and current!=release, 'Expected a different installed pool revision')
    kit.prepare(release)
    configs = {kit.ETC/k:v for k,v in kit.units(release,False).items()}
    assets = manifest(release)
    require(len(assets)>20 and len(list((release/'web').rglob('*.wasm')))==3, 'Incomplete asset package')
    trial_verified(kit,release)
    kit.wait_ready(False,15)
    verify_live(kit,current,release,configs)
    idle(kit)
    print('Ready to switch',current.name,'->',release.name,len(assets),'assets',flush=True)
    if not apply:
        return
    saved = Path(tempfile.mkdtemp(dir='/var/backups',prefix='am114-pool-upgrade-'))
    print('Rollback directory',saved,flush=True)
    for path in [*configs,*(APP/n for n in BASELINE)]:
        dest = saved/path.relative_to('/')
        dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(path,dest)
    (saved/'release.json').write_text(json.dumps(dict(before=current.name,after=release.name,assets=assets)))
    backup(INDEX,saved/'monitor.sqlite3')
    backup(JOBS/'scheduler.sqlite3',saved/'scheduler.sqlite3')
    staged = Path(tempfile.mkdtemp(dir=WEB.parent,prefix='.ingest-'))
    os.chmod(staged,0o750)
    shutil.chown(staged,group='am114mon')
    for name,sha in assets.items():
        file = staged/name
        file.parent.mkdir(parents=True,exist_ok=True)
        kit.run('install','-o','root','-g','am114mon','-m','0640',str(release/'web'/name),str(file))
        require(digest(file)==sha, 'Asset copy failed')
    kit.run('runuser','-u','am114mon','--','test','-r',str(staged/'video/ffmpeg-core.wasm'))
    idle(kit)
    system('stop',gateway)
    try:
        idle(kit)
        verify_live(kit,current,release,configs)
    except BaseException:
        system('start',gateway)
        raise
    previous = WEB.parent/('.ingest-prior-'+current.name)
    try:
        system('stop',scheduler,*workers)
        for path,data in configs.items():
            kit.write(path,data)
        for name in BASELINE:
            kit.run('install','-o','root','-g','am114mon','-m','0640',str(release/'monitor'/name),str(APP/name))
        if WEB.exists():
            WEB.rename(previous)
        staged.rename(WEB)
        system('daemon-reload')
        system('start',*workers,scheduler)
        kit.wait_ready(False,130)
        for port in kit.PORTS:
            info = kit.run('curl','--noproxy','*','--max-time','4','-fsS',f'http://127.0.0.1:{port}/api/prompt')
            require(json.loads(info)['exec_info']['queue_remaining']==0,'Unexpected worker queue')
        for key in ('am114-monitor','am114-policy'):
            system('is-active','--quiet',key)
        kit.run('runuser','-u','am114mon','--','env','PYTHONPATH=/opt/am114-monitor:/opt/am114-monitor/deps',
                '/usr/bin/python3','-B','-s','-c','from monitor import staff_114,canvas_extensions as ext; '
                'assert all((ext.WEB/n).is_file() for n in ext.ASSETS); assert ext.UPLOAD in ext.extension_paths()')
        system('start',gateway)
    except BaseException:
        print('Restoring previous pool and portal before reopening ingress.',flush=True)
        sp.run(['systemctl','stop',gateway,scheduler,*workers],check=False)
        for path in configs:
            kit.write(path,(saved/path.relative_to('/')).read_bytes())
        for name in BASELINE:
            kit.run('install','-o','root','-g','am114mon','-m','0640',str(saved/(APP/name).relative_to('/')),str(APP/name))
        if not staged.exists() and WEB.exists():
            WEB.rename(staged)
        if previous.exists() and not WEB.exists():
            previous.rename(WEB)
        system('daemon-reload')
        system('start',*workers,scheduler)
        kit.wait_ready(False,130)
        system('start',gateway)
        raise
    status = kit.run('curl','-sS','--noproxy','*','--cacert','/etc/comfy114-tls/root.crt','--retry','12',
                     '--retry-connrefused','--retry-delay','1','--max-time','5','-o','/dev/null','-w','%{http_code}',
                     'https://172.16.4.114/')
    require(status=='403','Verify device requirement on employee HTTPS')
    print('Pool updated. Employee ingress verified. Monitor and supplier processes retained.',flush=True)


if __name__ == '__main__':
    import install_114_pool as kit
    os.umask(0o022)
    with open('/run/am114-pool-update.lock','a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        update(release_path, kit, sys.argv[2]=='update')
