"""One-time drained handover from the legacy 114 canvas services to the enabled ComfyUI units."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess as sp
import tempfile
import time

APP = Path('/opt/am114-monitor/monitor')
INDEX = Path('/var/lib/am114-monitor/monitor.sqlite3')
JOBS = Path('/var/lib/am114-jobs')
ORIGINAL = {'source.py':'7aba2d3b19c7ec44c386c5d184c3674e9436b1523aa3938e03d72ee70b1755a8',
            'staff_114.py':'06de465b13e96fb7205160969ed5bbbf36bbe19ca3496359c5c7e9f2be5ab855'}


def query(path, sql):
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=4)) as db:
        return db.execute(sql).fetchall()


def backup(path, dest):
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db, closing(sqlite3.connect(dest)) as target:
        db.backup(target, pages=512)
        if target.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
            raise RuntimeError('Invalid database snapshot')


def handover(release, kit, apply=False):
    run, system, require = kit.run, kit.system, kit.require
    require(not JOBS.exists() and not JOBS.is_symlink(), 'Live scheduler already installed')
    mount = system('show','am114-policy','-p','BindPaths','--value').split(':')[0]
    require(kit.re.fullmatch('/home/ubuntu/work/am-acceptance[.][a-zA-Z0-9]+/worker',mount), 'Unexpected previous deployment')
    old = Path(mount)/'jobs'
    require(old.resolve()==old and old.stat().st_dev==JOBS.parent.stat().st_dev, 'Same-filesystem handoff required')
    workers = [kit.worker_name(port,False) for port in kit.PORTS]
    legacy = ['am114-canvas@'+str(i)+'.service' for i in range(1,9)]
    policy = ['am114-policy.socket','am114-policy.service']
    scheduler = 'am114-dispatch.service'
    # The verified trial must cover every port, running the exact same worker and queue code.
    trial = Path('/var/lib/am114-dispatch-test/scheduler.sqlite3')
    require([r[0] for r in query(trial,"SELECT DISTINCT worker_port FROM scheduler_jobs WHERE status='completed' ORDER BY 1")]==list(kit.PORTS), 'Trial coverage missing')
    pid = int(system('show','am114-dispatch-test','-p','MainPID','--value'))
    executable = next(Path(x.decode()) for x in Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\x00') if x.endswith(b'/pool_dispatch.py'))
    tested = executable.parents[1]
    for name in [*(f'deploy/{n}.py' for n in kit.MODULES),'deploy/pool_dispatch.py','utils/scheduler_store.py']:
        require((tested/name).read_bytes()==(release/name).read_bytes(), 'Release differs from trial: '+name)
    for name,sha in ORIGINAL.items():
        require(hashlib.sha256((APP/name).read_bytes().replace(b'\r\n',b'\n')).hexdigest()==sha, 'Monitor changed: '+name)
    for key in ('llm','wan','seedance','kling'):
        for name in ('provider_fields','provider_video','provider_faults','provider_methods','provider_wire'):
            other=Path('/opt/am114-providers/root-'+key)/(name+'.py')
            require(other.read_bytes().replace(b'\r\n',b'\n')==(release/'deploy'/other.name).read_bytes(), 'Provider changed: '+key+'/'+name)
    kit.prepare(release)
    configs = {kit.ETC/k:v for k,v in kit.units(release,False).items()}
    configs[kit.ETC/'am114-staff.service.d/99-pool.conf']='[Unit]\nWants=am114-dispatch.service\nAfter=am114-dispatch.service\n[Service]\nEnvironment=AM114_POOL=1\n'
    configs[kit.ETC/'am114-monitor.service.d/99-pool.conf']=f'[Service]\nBindReadOnlyPaths=\nBindReadOnlyPaths={JOBS}:/opt/am114-jobs\n'
    configs[kit.ETC/'am114-policy.service.d/99-pool.conf']=f'[Service]\nEnvironment=AM114_POOL=1\nBindPaths={JOBS}:/var/lib/am-lab/jobs\n'
    for path in [*configs,APP/'pool_gateway.py']:
        require(not path.exists() and not path.is_symlink(),'Refusing to overwrite '+str(path))
    oldconf=[kit.RUN/(name+'.d')/'80-lab.conf' for name in workers]
    for path in oldconf:
        require(path.is_file() and path.resolve()==path and path.stat().st_uid==0,'Unexpected previous configuration')
    def idle():
        require(not query(INDEX,'SELECT 1 FROM canvas_pending LIMIT 1'), 'Pending canvas receipt')
        require(not query(INDEX,"SELECT 1 FROM jobs WHERE status IN ('queued','waiting','running') LIMIT 1"),'Monitor has active tasks')
        require(not query(old/'scheduler.sqlite3',"SELECT 1 FROM scheduler_jobs WHERE status IN ('queued','waiting','running') LIMIT 1"),'Scheduler busy')
        for i in range(1,9):
            info = run('runuser','-u','am114mon','--','curl','--max-time','5','-fsS','--unix-socket',f'/run/am114-canvas-{i}/editor.sock','http://localhost/api/prompt')
            require(json.loads(info)['exec_info']['queue_remaining']==0,'Canvas busy')
        for key in kit.PROVIDERS:
            unit='am114-providers-'+key
            state=system('show',unit,'-p','ActiveState','--value')
            require(state=='inactive' or (state=='active' and system('show',unit,'-p','TasksCurrent','--value')=='1'),'Provider busy: '+key)
    idle()
    print('Drained. Trial code, provider interfaces and current monitor verified.',flush=True)
    if not apply:
        return
    saved=Path(tempfile.mkdtemp(dir='/var/backups',prefix='am114-before-pool-'))
    print('Rollback directory',saved,flush=True)
    for path in [*oldconf,*(APP/n for n in ORIGINAL)]:
        dest=saved/path.relative_to('/')
        dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(path,dest)
    (saved/'manifest.json').write_text(json.dumps(dict(old=str(old),release=str(release),new=list(map(str,configs))),indent=2))
    inode=(old/'scheduler.sqlite3').stat().st_ino
    kit.trial_stop()
    system('stop','am114-staff')
    try:
        idle()
    except BaseException:
        system('start','am114-staff')
        raise
    try:
        system('stop','am114-monitor',*policy,*legacy,*workers)
        backup(INDEX,saved/'monitor.sqlite3')
        backup(old/'scheduler.sqlite3',saved/'scheduler.sqlite3')
        backup(old/'history.sqlite3',saved/'history.sqlite3')
        old.rename(JOBS)
        old.mkdir(mode=0o755)
        require((JOBS/'scheduler.sqlite3').stat().st_ino==inode,'Source identity changed')
        run('setfacl','-m','u:am114mon:r-x,d:u:am114mon:r-x',str(JOBS))
        for path in oldconf:
            path.unlink()
        for path,text in configs.items():
            path.parent.mkdir(mode=0o755,parents=True,exist_ok=True)
            kit.write(path,text)
        for name in [*ORIGINAL,'pool_gateway.py']:
            kit.write(APP/name,(release/'monitor'/name).read_bytes(),0o640)
            shutil.chown(APP/name,'root','am114mon')
        system('daemon-reload')
        system('start',*workers,scheduler,*policy)
        kit.wait_ready(False,75)
        for port in kit.PORTS:
            reply=run('curl','--max-time','4','--noproxy','*','-fsS',f'http://127.0.0.1:{port}/api/prompt')
            require(json.loads(reply)['exec_info']['queue_remaining']==0,'Unexpected worker load')
        for path in JOBS.glob('scheduler.sqlite3*'):
            if path.name in ('scheduler.sqlite3','scheduler.sqlite3-shm','scheduler.sqlite3-wal'):
                run('setfacl','-m','u:am114mon:r--',str(path))
        system('start','am114-monitor')
        system('is-active','--quiet','am114-policy.service')
        run('runuser','-u','am114mon','--','/usr/bin/python3','-I','-c',
            'import sqlite3; db=sqlite3.connect("file:/var/lib/am114-jobs/scheduler.sqlite3?mode=ro",uri=True); assert db.execute("SELECT count(*) FROM scheduler_workers").fetchone()[0]==8')
        run('curl','-sS','--noproxy','*','--cacert','/etc/comfy114-tls/root.crt','--retry','10','--retry-connrefused','--retry-delay','1','--max-time','4','-o','/dev/null','https://172.16.4.114:8191/')
        system('disable','--no-reload',*legacy)
        system('enable','--no-reload',*workers,scheduler)
        system('daemon-reload')
        system('is-active','--quiet','am114-monitor')
    except BaseException:
        print('Restoring previous configuration with ingress closed.',flush=True)
        sp.run(['systemctl','stop','am114-monitor',*policy,scheduler,*workers],check=False)
        sp.run(['systemctl','disable','--no-reload',*workers,scheduler],check=False)
        for path in [*configs,APP/'pool_gateway.py']:
            path.unlink(missing_ok=True)
        if JOBS.exists():
            if old.exists():
                old.rmdir()
            JOBS.rename(old)
        for path in [*oldconf,*(APP/n for n in ORIGINAL)]:
            path.parent.mkdir(exist_ok=True)
            kit.write(path,(saved/path.relative_to('/')).read_bytes(),0o640 if path.parent==APP else 0o644)
            if path.parent==APP:
                shutil.chown(path,'root','am114mon')
        system('daemon-reload')
        system('enable',*legacy)
        system('start',*legacy,*workers,*policy,'am114-monitor','am114-staff')
        raise
    # Never roll back beneath accepted jobs after admission has reopened.
    system('start','am114-staff')
    status=run('curl','-sS','--noproxy','*','--cacert','/etc/comfy114-tls/root.crt','--retry','12','--retry-connrefused','--retry-delay','1','--max-time','5','-o','/dev/null','-w','%{http_code}','https://172.16.4.114/')
    require(status=='403','Check staff gateway device requirement')
    print('Employee gateway 443 reopened. Device certificate required. Monitor 8191 online.',flush=True)
