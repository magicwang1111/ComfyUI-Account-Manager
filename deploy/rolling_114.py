"""Switch only the /pool bind of a drained instance. Called by the gated staging driver."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile

if __package__:
    from . import roll_114 as roll, runtime_114 as live
else:
    import roll_114 as roll, runtime_114 as live

check = roll.check


def binding(original, source, target):
    old = (source+':/pool').encode()
    check(original.count(old)==1 and any(line.startswith(b'BindReadOnlyPaths=') and
          old in line.split(b'=',1)[1].split() for line in original.splitlines()), 'Unexpected unit mapping')
    return original.replace(old, (target+':/pool').encode())


def require_version(row, files, bootstrap):
    check(not row['newer'], 'Worker files changed since process start')
    check(row['bootstrap']==bootstrap and row['files']==files, 'Worker version drift')


def switch(db, kit, port, prior, target, plan, backup):
    unit = f'comfyui@{port}.service'
    path = kit.ETC/unit
    check(live.show(unit,'FragmentPath')==str(path) and not live.show(unit,'DropInPaths')
          and path.resolve()==path and not path.stat().st_uid and not path.stat().st_mode & 0o022,
          'Unexpected unit source')
    check(live.worker(port)==prior, 'Worker changed before maintenance')
    original = path.read_bytes()
    check(hashlib.sha256(original).hexdigest()==prior['unit'], 'Unit changed')
    updated = binding(original, prior['source'], target)
    (backup/unit).write_bytes(original)

    def install(data):
        check(path.read_bytes() in (original,updated), 'Concurrent unit change')
        kit.write(path,data)
        kit.system('daemon-reload')

    def verify(pid, reverting):
        now = live.worker(port)
        check(now['pid']==pid and pid!=prior['pid'], 'Probe PID mismatch')
        check(now['source']==(prior['source'] if reverting else target), 'Wrong running mount')
        require_version(now, prior['files'] if reverting else plan['worker'], plan['bootstrap'])

    return roll.roll(db,port,lambda slot:install(updated),verify=verify,rollback=lambda slot:install(original))


def batch(kit, release, plan, db, backup):
    target = str(release/'worker')
    check(live.tree(release/'worker')==plan['worker'], 'Candidate package mismatch')
    before = live.inventory()
    check(live.fingerprint(before['shared'])==plan['shared'] and
          before['shared']['folder_paths_sha256']==plan['folder_paths_sha256'], 'Shared dependency drift')
    check(not db.execute('select 1 from scheduler_draining_workers').fetchone(),'Maintenance active')
    for row in before['workers'].values():
        require_version(row, plan['worker'] if row['source']==target else plan['previous'],plan['bootstrap'])
    (backup/'plan.json').write_text(json.dumps(dict(ref=release.name,plan=plan,before=before)))
    skipped = []
    for port in live.PORTS:
        row = before['workers'][str(port)]
        if row['source']==target:
            continue
        if not switch(db,kit,port,row,target,plan,backup):
            skipped.append(port)
    check(not skipped, f'Incomplete release, busy ports: {skipped}')
    after = live.inventory()
    for row in after['workers'].values():
        check(row['source']==target,'Incomplete rollout')
        require_version(row,plan['worker'],plan['bootstrap'])
    check(live.fingerprint(after['shared'])==plan['shared'], 'Shared dependencies changed during rollout')
    kit.wait_ready(False,15)
    (backup/'completed.json').write_text(json.dumps(after))


def run(kit,release,plan):
    import fcntl
    check(release.name==plan['ref'] and release.parent==kit.BASE/'releases','Invalid release')
    with open('/run/am114-roll.lock','a') as lock, open('/run/am114-pool-update.lock','a') as pool:
        for handle in (lock,pool):
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        kit.prepare(release)
        kit.wait_ready(False,15)
        backup = Path(tempfile.mkdtemp(dir='/var/backups',prefix='am114-workers-'))
        print('Worker rollback units and audit',backup,flush=True)
        with closing(sqlite3.connect(live.JOBS.as_uri()+'?mode=rw',uri=True,timeout=10)) as db:
            batch(kit,release,plan,db,backup)
