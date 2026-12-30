"""Restore supported 114 preview names for stopped slots. Dry run by default."""
import json, os, re, sqlite3, subprocess as sp
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlencode, parse_qsl
from uuid import UUID

OUTPUT = Path('/home/ubuntu/work/ComfyUI/output')
REG = Path('/etc/am114-native')
PREFIX = {'ComfyUI-Seedance Preview Video':'Seedance', 'Wan 3.0 API Preview Video':'video/Wan3',
          'Comfyui-Kling-Wrapper Preview Video':'video/Kling', 'MiniMax H3 Preview Video':'video/MiniMax'}


def check(ok):
    if not ok:
        raise RuntimeError('Unexpected history or media binding')


def receipts():
    evidence = defaultdict(list)
    for provider,stem in [('seedance','Seedance'),('wan','video/Wan3'),('kling','video/Kling')]:
        lines = sp.check_output(['journalctl','-u','am114-providers-'+provider,'--since','2026-12-29',
                                 '-o','cat'],text=True).splitlines()
        done = {tuple(x.split()[1:]) for x in lines if x.startswith('delivered ')}
        for line in lines:
            if not line.startswith('invoke '):continue
            _,job,node,kind = line.split(' ',3)
            if (job,node) in done and ('Video' in kind or '2Video' in kind):
                evidence[job].append(stem)
    return evidence


def plan(slot, evidence):
    directory = REG/str(slot)
    accounts = json.loads((directory/'accounts.json').read_bytes())
    db = Path(f'/var/lib/am114-canvas-{slot}/pending.sqlite3')
    jobs = sqlite3.connect('file:/var/lib/am114-jobs/scheduler.sqlite3?mode=ro',uri=True)
    changes = []
    with sqlite3.connect(db.as_uri()+'?mode=ro',uri=True) as conn:
        for job,token,raw in conn.execute('select job,token,record from media_history'):
            h = json.loads(raw)
            row = jobs.execute('select status,finished_at from scheduler_jobs where prompt_id=?',(job,)).fetchone()
            if not row or row[0]!='completed':continue
            for node,ui in h['outputs'].items():
                for f in ui.get('video',[]):
                    if not re.fullmatch(r'tmp[\w-]{8}\.mp4', f['filename']):continue
                    stem = PREFIX.get(h['prompt'][2].get(node,{}).get('class_type'))
                    if not stem and node=='recovered' and len(evidence[job])==1:
                        stem = evidence[job][0]
                    if not stem:continue
                    date,user,task,scratch = f['subfolder'].split('/')
                    check(user==accounts[token] and task==UUID(job).hex and scratch.startswith('video_'))
                    src = OUTPUT/f['subfolder']/f['filename']
                    check(src.resolve(strict=True)==src and src.is_relative_to(OUTPUT) and src.stat().st_nlink==1)
                    if len(list(src.parent.glob('*.mp4')))!=1:continue
                    stamp = datetime.fromtimestamp(row[1],timezone(timedelta(hours=8))).strftime('%Y%m%d_%H%M%S')
                    dst = src.parent.parent/(stem+'_'+stamp+'_00001_.mp4')
                    check(not dst.exists() and dst.resolve()==dst and not any(c[1]==job for c in changes))
                    for i,url in enumerate(ui.get('video_url',[])):
                        args = dict(parse_qsl(url.partition('?')[2]))
                        if args.get('filename')==src.name and args.get('subfolder')==f['subfolder']:
                            args.update(filename=dst.name,subfolder=str(dst.parent.relative_to(OUTPUT)))
                            ui['video_url'][i]='/api/view?'+urlencode(args)
                    f.update(filename=dst.name,subfolder=str(dst.parent.relative_to(OUTPUT)))
                    record = json.dumps(h,allow_nan=False)
                    check(src.name not in record)
                    changes.append((stem,job,raw,record,str(src),str(dst)))
    return db,changes


def apply(slot,db,changes,backup):
    if not changes:return
    check(sp.check_output(['systemctl','show','-p','ActiveState','--value',f'comfyui@{8179+slot}'],text=True) == 'inactive\n')
    alias = REG/str(slot)/'video_aliases.json'
    old = json.loads(alias.read_bytes()) if alias.exists() else {}
    (backup/f'{slot}.json').write_text(json.dumps([old,changes]))
    moved = []
    try:
        with sqlite3.connect(db) as conn:
            for _,job,before,after,a,b in changes:
                src,dst = Path(a),Path(b)
                check(src.resolve(strict=True)==src and dst.resolve()==dst and not dst.exists())
                if not dst.parent.exists():
                    dst.parent.mkdir(mode=0o700)
                    os.chown(dst.parent,src.stat().st_uid,src.stat().st_gid)
                    sp.run(['setfacl','-m','u:ubuntu:rx',dst.parent],check=True)
                src.rename(dst)
                moved.append((src,dst))
                old[str(src.relative_to(OUTPUT))]=str(dst.relative_to(OUTPUT))
                check(conn.execute('update media_history set record=? where job=? and record=?',
                                   (after,job,before)).rowcount==1)
            temp = alias.with_suffix('.new')
            temp.write_text(json.dumps(old))
            os.chown(temp,0,(alias.parent/'accounts.json').stat().st_gid)
            temp.chmod(0o640)
            temp.replace(alias)
    except BaseException:
        for src,dst in reversed(moved):dst.rename(src)
        raise


if __name__=='__main__':
    evidence = receipts()
    for slot in range(1,9):
        _,changes = plan(slot,evidence)
        print(slot,dict(Counter(c[0] for c in changes)))
