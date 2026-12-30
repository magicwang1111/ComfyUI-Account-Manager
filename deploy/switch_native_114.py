"""Cut over the 114 pool after testing a private worker. Run from a root-owned release."""
import os, sys, hashlib, json, shutil, sqlite3, subprocess as sp, tempfile, time
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parent))
from restore_114_media import BASE, REG, JOBS, assignments, check, day, migrate, provision, rows, state

HERE = Path(__file__).resolve().parent
ETC = Path('/etc/systemd/system')
UNITS = [f'comfyui@{p}.service' for p in range(8180,8188)]
DISPATCH = 'am114-dispatch'
STAFF = 'am114-staff'
POOL = Path('/opt/am114-pool/releases/43f672c20f29bcd41ab6ad8b24f99dcf924d6ffe/worker-api-86fbcdd40abd')
NEW = HERE/'worker'
BEFORE = dict(pool_home='e82ac731f03ba25978786a4b63e2cf7d28a5f9c544e53776cb52e0a72a45d4f0',
              canvas_workspace='783c64b36faafb51c9ab5fd46b64f6cdb418cc3af1be0f21addd62f42bd940a8',
              canvas_media='15e7b49b8c832449fed37968c2c1eaa8c9642fc294e5bdcf06234b68116f009d',
              pool_media='f4ece9e847cb9563b01c7435eca23178ac7b7a45f3cb3f4f608a2579dda85d1b',
              provider_worker='9f25a68d9fb48c9427622d3814b82441b7e5da37b40a7ff7cbaadda8ee99b639')


def system(*args):
    return sp.check_output(['systemctl',*args],timeout=150,text=True).strip()


def config(slot):
    port=8179+slot
    original=(ETC/UNITS[slot-1]).read_text()
    check(str(POOL)+':/pool' in original and 'AM114_NATIVE' not in original)
    text=original.replace(str(POOL)+':/pool',str(NEW)+':/pool')
    for k in ('input','output'):
        text=text.replace(f'--{k}-directory {state(slot)}/{k}',f'--{k}-directory {BASE}/{k}')
    # RootDirectory hides /home. Expose the three original host paths at identical
    # absolute paths without a separate copy or a second destination tree.
    return text.replace('WorkingDirectory=/ComfyUI',f'''WorkingDirectory=/ComfyUI
BindPaths={BASE}/input {BASE}/output {BASE}/temp/{port}
BindReadOnlyPaths={REG}/{slot}
Environment=AM114_NATIVE_PORT={port} AM114_NATIVE_ACCOUNTS={REG}/{slot}/accounts.json''')


def ready(names):
    until=time.monotonic()+110
    while time.monotonic()<until:
        if all((Path('/run')/name/'editor.sock').is_socket() for name in names):
            for name in names:
                data=sp.check_output(['runuser','-u','am114mon','--','curl','-fsS','--max-time','4',
                                      '--unix-socket',f'/run/{name}/editor.sock','http://localhost/api/prompt'])
                check(json.loads(data)['exec_info']['queue_remaining']==0)
            return
        time.sleep(1)
    raise RuntimeError('Worker startup timeout')


def test():
    for name,h in BEFORE.items():
        check(hashlib.sha256((POOL/(name+'.py')).read_bytes()).hexdigest()==h,'Worker changed')
    if not NEW.exists():
        shutil.copytree(POOL,NEW)
    for name in [*BEFORE,'native_media']:
        shutil.copyfile(HERE/(name+'.py'),NEW/(name+'.py'))
    provision(assignments(),{day(time.time()),day(time.time()+86400)})
    unit='am114-native-check'
    trial=Path('/var/lib')/unit
    if not trial.exists():
        sp.run(['install','-d','-o','amcanvas1','-g','amcanvas1','-m','0700',trial],check=True)
    sp.run(['runuser','-u','amcanvas1','--','mkdir','-p',trial/'user'],check=True)
    path=Path('/run/systemd/system')/(unit+'.service')
    check(not path.exists())
    text=config(1).replace('StateDirectory=am114-canvas-1','StateDirectory='+unit).replace(
        'RuntimeDirectory=am114-canvas-1','RuntimeDirectory='+unit).replace('/var/lib/am114-canvas-1','/var/lib/'+unit)
    path.write_text(text.replace('PrivateNetwork=no','PrivateNetwork=yes').replace('StandardError=null','StandardError=journal').replace('Restart=on-failure','Restart=no'))
    system('daemon-reload')
    try:
        system('start',unit)
        for _ in range(90):
            if (Path('/run')/unit/'editor.sock').is_socket():break
            time.sleep(1)
            check(system('show',unit,'-p','ActiveState','--value')=='active','Isolated worker failed')
        ready([unit])
        pid=system('show',unit,'-p','MainPID','--value')
        for k in ('input','output','temp/8180'):
            check((BASE/k).samefile(Path('/proc/'+pid+'/root'+str(BASE))/k))
        print('Private worker started. Native directories have identical inodes.',flush=True)
    finally:
        system('stop',unit)
        path.unlink()
        system('daemon-reload')



def idle():
    check(not rows(JOBS,"SELECT 1 FROM scheduler_jobs WHERE status IN ('running','waiting','queued') LIMIT 1"),'Jobs in progress')
    check(not rows(JOBS,'SELECT 1 FROM scheduler_workers WHERE active_prompt_id IS NOT NULL'),'Worker busy')
    for slot in range(1,9):
        check(not (state(slot)/'executions/current.json').exists())
        check(not rows(state(slot)/'pending.sqlite3','SELECT 1 FROM pending WHERE item IS NOT NULL LIMIT 1'))


def save(backup):
    for name in UNITS:
        shutil.copy2(ETC/name,backup/name)
    with (backup/'history.json').open('xb') as out:
        sp.run(['runuser','-u','am114mon','--','python3','-IB',HERE/'snapshot_114_media.py'],stdout=out,check=True)
    paths=[]
    for slot in range(1,9):
        path=state(slot)
        paths.extend([str(path/'workspaces'),str(path/'pending.sqlite3')])
    sp.run(['tar','--acls','-cf',backup/'media.tar','-C','/',*[p[1:] for p in paths]],check=True)
    sp.run(['tar','--compare','--acls','-f',backup/'media.tar','-C','/'],check=True)


def revert(backup):
    system('stop',DISPATCH,*UNITS)
    for name in UNITS:
        shutil.copy2(backup/name,ETC/name)
    journal=backup/'moves.jsonl'
    if journal.exists():
        for line in reversed(journal.read_text().splitlines()):
            a,b=map(Path,json.loads(line))
            check(a.resolve()==a and b.resolve()==b and b.is_relative_to(BASE) and a.is_relative_to('/var/lib'))
            if not a.exists():
                b.rename(a)
    for slot in range(1,9):
        with sqlite3.connect(state(slot)/'pending.sqlite3') as db:
            db.execute('DROP TABLE IF EXISTS media_history')
    system('daemon-reload')
    system('start',*UNITS,DISPATCH)
    ready([f'am114-canvas-{i}' for i in range(1,9)])


def timer():
    name='am114-native-accounts'
    (ETC/(name+'.service')).write_text(f'''[Unit]
Description=Provision native account directories on new assignments or date rollover
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -IB {HERE}/restore_114_media.py --provision
PrivateNetwork=yes
PrivateTmp=yes
UMask=0027
''')
    (ETC/(name+'.timer')).write_text('''[Unit]
Description=Check native account directory assignments
[Timer]
OnBootSec=5s
OnUnitInactiveSec=15s
AccuracySec=2s
[Install]
WantedBy=timers.target
''')
    system('daemon-reload')
    system('enable','--now',name+'.timer')
    system('start',name+'.service')


def switch():
    idle()
    for slot in range(1,9):
        check(not rows(state(slot)/'pending.sqlite3',"SELECT 1 FROM sqlite_master WHERE name='media_history'"))
    for name in [*BEFORE,'native_media']:
        check((NEW/(name+'.py')).read_bytes()==(HERE/(name+'.py')).read_bytes())
    configs={unit:config(i) for i,unit in enumerate(UNITS,1)}
    backup=Path(tempfile.mkdtemp(prefix='am114-native-',dir='/var/backups'))
    print('Backup',backup,flush=True)
    system('stop',STAFF)
    try:
        idle()
        save(backup)
        idle()
        system('stop',DISPATCH,*UNITS)
        try:
            migrate(backup,True)
            for unit,text in configs.items():
                (ETC/unit).write_text(text)
            system('daemon-reload')
            system('start',*UNITS)
            ready([f'am114-canvas-{i}' for i in range(1,9)])
            sp.run(['runuser','-u','am114mon','--','python3','-IB',HERE/'verify_native_114.py'],check=True)
            timer()
            system('start',DISPATCH)
            system('is-active','--quiet',DISPATCH)
        except BaseException:
            print('Reverting before staff access',flush=True)
            revert(backup)
            raise
    finally:
        system('start',STAFF)
    print('Staff service',system('is-active',STAFF),flush=True)


if __name__=='__main__':
    check(os.getuid()==0 and HERE.owner()=='root')
    if sys.argv[1:]==['test']:test()
    elif sys.argv[1:]==['apply']:switch()
    elif sys.argv[1:]==['idle']:idle()
    else:raise SystemExit('Expected test, idle or apply')
