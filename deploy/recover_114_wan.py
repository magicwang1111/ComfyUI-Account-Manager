"""Recover a delivered Wan video from a failed handoff without resubmission.

Run with the 114 runtime. Dry run by default. Preserve failure and billing history.
"""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import sqlite3
import subprocess
from urllib.parse import urlencode
from uuid import UUID


def check(value):
    if not value:
        raise RuntimeError('Unexpected delivery or ownership')


def recover(sequence, apply=False):
    import av
    scheduler = sqlite3.connect('file:/var/lib/am114-jobs/scheduler.sqlite3?mode=ro',uri=True)
    job, owner, port, payload, stamp = scheduler.execute(
        "select prompt_id,owner_id,worker_port,payload,finished_at from scheduler_jobs where sequence=? and status='failed'",
        (sequence,)).fetchone()
    slot = json.loads(payload)[3]['home']
    check(1<=slot<=8 and 8180<=port<=8187)
    assignments = sqlite3.connect('file:/var/lib/am114-slots/assignments.sqlite3?mode=ro',uri=True)
    token, = assignments.execute('select token from workspaces where uid=? and slot=?',(owner,slot)).fetchone()
    db = sqlite3.connect(f'file:/var/lib/am114-canvas-{slot}/pending.sqlite3?mode=rw',uri=True)
    raw, = db.execute('select record from media_history where job=? and token=?',(job,token)).fetchone()
    h = json.loads(raw)
    check(h['prompt'][1]==job and h['status']['status_str']=='error')
    graph = h['prompt'][2]
    target, = [n for n in h['prompt'][4] if graph[n]['class_type']=='Wan 3.0 API Preview Video']
    node, index = graph[target]['inputs']['video_url']
    check(index==0 and graph[node]['class_type']=='HappyWan Preview Reference To Video')
    key = hashlib.sha256(node.encode()).hexdigest()
    task = UUID(job).hex
    root = Path(f'/var/lib/am114-canvas-{port-8179}/executions')/task
    src = root/'private'/(key+'.ret')
    check(src.resolve(strict=True)==src and not (root/'started').exists())
    data = src.read_bytes()
    check(data[:10]==b'AMW1R\0\0\0\x03P' and data[18:22]==b'ftyp')
    size = int.from_bytes(data[10:14],'big')
    video = data[14:14+size]
    check(len(video)==size)
    with av.open(io.BytesIO(video)) as media:
        stream = media.streams.video[0]
        count = sum(1 for frame in media.decode(video=0))
        check(count>0 and (not stream.frames or count==stream.frames))
        print(sequence,stream.width,stream.height,count,'frames',size,'bytes')
    user = json.loads(Path(f'/etc/am114-native/{slot}/accounts.json').read_bytes())[token]
    check(user and user not in ('.','..') and '/' not in user)
    at = datetime.fromtimestamp(stamp,timezone(timedelta(hours=8)))
    base = Path('/home/ubuntu/work/ComfyUI/output')
    account = base/at.date().isoformat()/user
    uid = pwd.getpwnam(f'amcanvas{slot}').pw_uid
    check(account.resolve(strict=True)==account and account.stat().st_uid==uid)
    folder = account/task/'video'
    path = folder/at.strftime('Wan3_%Y%m%d_%H%M%S_00001_.mp4')
    check(path.resolve()==path)
    desc = dict(type='output',subfolder=str(folder.relative_to(base)),filename=path.name)
    output = {target:dict(video=[desc],video_url=['/api/view?'+urlencode(desc)])}
    check(not h['outputs'] or h['outputs']==output)
    if not apply:
        return
    for p in (folder.parent,folder):
        if not p.exists():
            p.mkdir(mode=0o700)
            os.chown(p,uid,account.stat().st_gid)
        check(p.stat().st_uid==uid)
        subprocess.run(['setfacl','-m','u:ubuntu:rx',p],check=True)
    if not path.exists():
        with path.open('xb') as f:
            os.fchmod(f.fileno(),0o600)
            f.write(video)
            f.flush()
            os.fsync(f.fileno())
            os.fchown(f.fileno(),uid,account.stat().st_gid)
    check(path.stat().st_nlink==1 and path.stat().st_uid==uid and path.read_bytes()==video)
    subprocess.run(['setfacl','-m','u:ubuntu:r',path],check=True)
    if not h['outputs']:
        backup = Path('/var/backups')/('am114-recovery-'+task)
        backup.mkdir(mode=0o700,exist_ok=True)
        (backup/'original.json').write_text(raw)
        h['outputs'] = output
        with db:
            check(db.execute('update media_history set record=? where job=? and token=? and record=?',
                             (json.dumps(h),job,token,raw)).rowcount==1)
    print('Recovered',sequence,path.name)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sequence',type=int)
    parser.add_argument('--apply',action='store_true')
    args = parser.parse_args()
    recover(args.sequence,args.apply)
