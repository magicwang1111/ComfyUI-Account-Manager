"""114 original ComfyUI account tree. Inspect first, move only while drained."""
import argparse
from collections import Counter
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import sqlite3
import subprocess as sp
import sys
import time
from urllib.parse import parse_qsl, urlencode
from uuid import UUID

if __package__:
    from .native_media import BASE, day
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from native_media import BASE, day

REG = Path('/etc/am114-native')
STATE = Path('/var/lib')
SLOTS = STATE/'am114-slots/assignments.sqlite3'
JOBS = STATE/'am114-jobs/scheduler.sqlite3'


def check(ok, reason='Invalid media migration state'):
    if not ok:
        raise RuntimeError(reason)


def rows(path, sql):
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        return db.execute(sql).fetchall()


def assignments():
    users = json.loads((STATE/'am114-monitor/users_db.json').read_bytes())
    seen, accounts = set(), []
    for uid, slot, token in rows(SLOTS, 'SELECT uid,slot,token FROM workspaces'):
        name = users[uid.removeprefix('editor:')]['username']
        check(slot in range(1,9) and re.fullmatch('[0-9a-f]{32}', token))
        check(re.fullmatch(r'[\w-]{1,80}', name) and name.casefold() not in seen | {'public','3d'})
        seen.add(name.casefold())
        accounts.append((uid,slot,token,name))
    return accounts


def state(slot):
    return STATE/f'am114-canvas-{slot}'


def ensure(path):
    check(path.resolve() == path and (not path.exists() or path.is_dir()))


def grant(path, user, mode):
    sp.run(['setfacl','-m',f'u:{user}:{mode}',str(path)],check=True)


def provision(accounts, dates):
    maps = {}
    for slot in range(1,9):
        folder = REG/str(slot)
        folder.mkdir(parents=True,exist_ok=True)
        file = folder/'accounts.json'
        maps[slot] = json.loads(file.read_bytes()) if file.exists() else {}
    owners = {v.casefold():(k,t) for k,m in maps.items() for t,v in m.items()}
    for _,slot,t,name in accounts:
        check(owners.get(name.casefold(),(slot,t)) == (slot,t) and maps[slot].get(t,name)==name,
              'Account rename or recycled username requires explicit migration')
        maps[slot][t] = name
    for path in [BASE/'input',BASE/'output',BASE/'temp']:
        ensure(path)
        check(path.is_dir())
    for date in dates:
        folder = BASE/'output'/date
        ensure(folder)
        folder.mkdir(mode=0o750,exist_ok=True)
        grant(folder,'ubuntu','rx')
    for slot,mapping in maps.items():
        user = f'amcanvas{slot}'
        identity = pwd.getpwnam(user)
        tmp = BASE/'temp'/str(8179+slot)/'temp'
        ensure(tmp)
        for folder in (BASE/'input',BASE/'output',tmp.parent,tmp,*(BASE/'output'/d for d in dates)):
            grant(folder,user,'rx' if folder in (BASE/'input',BASE/'output') or folder.parent==BASE/'output' else 'x')
        for name in mapping.values():
            for folder in (BASE/'input'/name,tmp/name,*(BASE/'output'/d/name for d in dates)):
                ensure(folder)
                if not folder.exists():
                    folder.mkdir(mode=0o700)
                    os.chown(folder,identity.pw_uid,identity.pw_gid)
                check(folder.stat().st_uid == identity.pw_uid, 'Destination owner conflict')
                grant(folder,'ubuntu','rx')
                sp.run(['setfacl','-m','d:u:ubuntu:rX',str(folder)],check=True)
        file = REG/str(slot)/'accounts.json'
        data = json.dumps(mapping,sort_keys=True).encode()
        if not file.exists() or file.read_bytes()!=data:
            tmpfile = file.with_suffix('.new')
            tmpfile.write_bytes(data)
            os.chown(tmpfile,0,identity.pw_gid)
            tmpfile.chmod(0o640)
            tmpfile.replace(file)


def repair_read_access():
    # A rename retains the old ACL. New private writes also mask inherited ACLs
    # with 0600/0700. Only the host operator needs read access upon delivery.
    import stat
    workers = {pwd.getpwnam(f'amcanvas{i}').pw_uid for i in range(1,9)}
    roots = [BASE/'input',BASE/'output']
    for port in range(8180,8188):
        parent = BASE/'temp'/str(port)/'temp'
        ensure(parent)
        if parent.stat().st_mode & 0o050 != 0o050:
            grant(parent,'ubuntu','rx')
        roots.append(parent)
    changed = 0
    for root in roots:
        ensure(root)
        for _,dirs,files,fd in os.fwalk(root,follow_symlinks=False):
            for name in dirs+files:
                if name.startswith('.'):
                    continue
                try:
                    st = os.stat(name,dir_fd=fd,follow_symlinks=False)
                    directory = stat.S_ISDIR(st.st_mode)
                    if st.st_uid not in workers or st.st_mode & 0o070:
                        continue
                    if not directory and (not stat.S_ISREG(st.st_mode) or st.st_nlink!=1):
                        continue
                    handle = os.open(name,os.O_PATH|os.O_NOFOLLOW,dir_fd=fd)
                except FileNotFoundError:
                    continue
                try:
                    if not os.path.samestat(st,os.fstat(handle)):
                        continue
                    # Pin the inode even if the file is replaced mid-scan.
                    mode = 'rx' if directory else 'r'
                    sp.run(['setfacl','-m',f'u:ubuntu:{mode}',f'/proc/self/fd/{handle}'],
                           pass_fds=(handle,),check=True)
                    changed += 1
                finally:
                    os.close(handle)
    return changed


def inventory(path):
    result = {}
    ensure(path)
    for f in path.rglob('*'):
        check(not f.is_symlink())
        if f.is_dir():
            continue
        check(f.is_file() and f.stat().st_nlink==1)
        with f.open('rb') as inp:
            result[str(f.relative_to(path))] = hashlib.file_digest(inp,'sha256').hexdigest()
    return result


def plan(accounts):
    jobs = {UUID(j).hex:(j,u,status,start,end) for j,u,status,start,end in rows(JOBS,
            'SELECT prompt_id,owner_id,status,submitted_at,finished_at FROM scheduler_jobs')}
    moves, records, counts, dates = [], [], Counter(), set()
    for uid,slot,t,name in accounts:
        old = state(slot)/'workspaces'/t
        ensure(old)
        for kind,dst in [('input',BASE/'input'/name),('temp',BASE/'temp'/str(8179+slot)/'temp'/name)]:
            for f in (old/kind).glob('*'):
                moves.append((f,dst/f.name))
                counts[kind] += 1
        for f in (old/'output').glob('*'):
            ensure(f)
            if not any(f.rglob('*')):
                continue
            item = jobs.get(f.name)
            if item:
                j,owner,status,start,end = item
                check(uid==owner,'Wrong job owner')
                d = day(end or start)
                if status=='completed':
                    records.append((slot,t,j,start,end,d,name,f))
                counts[status]+=1
            else:
                d = day(f.stat().st_mtime)
                counts['unindexed']+=1
            dates.add(d)
            moves.append((f,BASE/'output'/d/name/f.name))
    for a,b in moves:
        check(a.resolve()==a and b.resolve()==b and not b.exists() and a.stat().st_dev==BASE.stat().st_dev)
    print('Migration inventory',dict(counts),'accounts',len(accounts),'dates',sorted(dates),flush=True)
    return moves,records,dates


def history(job,start,end,folder,files,record):
    # A lost graph cannot be regenerated from media. Only publish verified outputs.
    if record is None:
        messages = [[event,dict(timestamp=int(ts*1000),prompt_id=job)] for event,ts in
                    [('execution_start',start),('execution_success',end)]]
        record = dict(prompt=[0,job,{},dict(create_time=int(start*1000)),[]],meta={},
                      status=dict(status_str='success',completed=True,messages=messages),outputs={})
    check(record['prompt'][1]==job and len(record['prompt'])==5)
    outputs = record['outputs']
    jobhex = UUID(job).hex
    def convert(f):
        sub = f.get('subfolder','')
        check(sub==jobhex or sub.startswith(jobhex+'/'))
        relative = (Path(sub).relative_to(jobhex)/f['filename']).as_posix()
        check(relative in files)
        f['subfolder'] = folder + sub[len(jobhex):]
        return f
    for output in outputs.values():
        for values in output.values():
            if isinstance(values,list):
                for f in values:
                    if isinstance(f,dict) and f.get('type')=='output' and 'filename' in f:
                        convert(f)
        for i,url in enumerate(output.get('video_url',[])):
            check(url.startswith('/api/view?'))
            f = convert(dict(parse_qsl(url[10:])))
            output['video_url'][i] = '/api/view?'+urlencode(f)
            if f not in output.setdefault('video',[]):
                output['video'].append(f)
    if not outputs:
        merged = [f for f in files if re.fullmatch(r'video_[\w-]+/[a-f0-9]{32}\.mp4',f)]
        for f in sorted(merged if len(merged)==1 and len(files)>1 else files):
            p = Path(folder)/f
            kind = 'video' if p.suffix=='.mp4' else 'images' if p.suffix in ('.jpg','.png','.webp') else None
            if kind:
                outputs.setdefault('recovered',{}).setdefault(kind,[]).append(
                    dict(type='output',filename=p.name,subfolder=p.parent.as_posix()))
    return record


def migrate(backup,apply=False):
    accounts = assignments()
    moves,records,dates = plan(accounts)
    snapshots = json.loads((backup/'history.json').read_bytes())
    prepared = []
    for slot,t,j,start,end,d,name,f in records:
        snapshot = snapshots.get(j)
        if snapshot:
            check(snapshot[0]==t)
        record = history(j,start,end,f'{d}/{name}/{f.name}',inventory(f),snapshot[1] if snapshot else None)
        prepared.append((end,slot,j,t,json.dumps(record,allow_nan=False)))
    existing = {r[2] for r in prepared}
    bindings = {t:(uid,slot) for uid,slot,t,_ in accounts}
    for j,uid,status,end in rows(JOBS,'SELECT prompt_id,owner_id,status,finished_at FROM scheduler_jobs'):
        if j in snapshots and j not in existing and status in ('failed','completed'):
            t,record = snapshots[j]
            owner,slot = bindings[t]
            check(owner==uid and len(record['prompt'])==5)
            prepared.append((end,slot,j,t,json.dumps(record,allow_nan=False)))
    print('Verified history',len(prepared),'live snapshots',len(snapshots),flush=True)
    if not apply:
        return
    for unit in ['am114-staff','am114-dispatch',*[f'comfyui@{p}' for p in range(8180,8188)]]:
        check(sp.check_output(['systemctl','show',unit,'-p','ActiveState','--value']).strip()==b'inactive')
    provision(accounts,dates|{day(time.time()),day(time.time()+86400)})
    with (backup/'moves.jsonl').open('x') as journal:
        for a,b in moves:
            check(not b.exists() and a.resolve()==a and b.resolve()==b)
            journal.write(json.dumps([str(a),str(b)])+'\n')
            journal.flush()
            os.fsync(journal.fileno())
            a.rename(b)
            check(not a.exists() and b.exists())
    for slot in range(1,9):
        with closing(sqlite3.connect(state(slot)/'pending.sqlite3')) as db, db:
            db.execute('CREATE TABLE media_history(job TEXT PRIMARY KEY,token TEXT,record TEXT)')
            db.executemany('INSERT INTO media_history VALUES(?,?,?)',
                [(j,t,raw) for _,s,j,t,raw in sorted(prepared) if s==slot])


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup',type=Path)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--provision',action='store_true')
    args=parser.parse_args()
    if args.provision:
        accounts = assignments()
        stamp = REG/'stamp'
        version = hashlib.sha256(json.dumps([day(time.time()),sorted(accounts)]).encode()).hexdigest()
        if not stamp.exists() or stamp.read_text()!=version:
            provision(accounts,{day(time.time()),day(time.time()+86400)})
            stamp.write_text(version)
        repair_read_access()
    elif args.backup:
        migrate(args.backup,args.apply)
    else:
        plan(assignments())
