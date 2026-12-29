"""Read only explicitly supplied acceptance IDs. Return timings and counts, never graphs or raw logs."""
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import uuid


def audit(ids, *, trial=False, editor=None):
    assert 0 < len(ids) <= 64 and all(str(uuid.UUID(job,version=4))==job for job in ids)
    db = 'am114-dispatch-test' if trial else 'am114-jobs'
    def read(name):
        db=sqlite3.connect(f'file:/var/lib/{name}.sqlite3?mode=ro',uri=True)
        db.row_factory=sqlite3.Row
        return db
    scheduler=read(db+'/scheduler')
    report=None if trial else read('am114-monitor/monitor')
    fields='status,wait_round,worker_port,ingress_port,owner_id,submitted_at,finished_at'
    records={}
    for job in ids:
        row=dict(scheduler.execute(f'SELECT {fields},concurrency_limit FROM scheduler_jobs WHERE prompt_id=?',(job,)).fetchone())
        if report:
            mirror=dict(report.execute(f'SELECT {fields} FROM jobs WHERE prompt_id=?',(job,)).fetchone())
            assert all(row[k]==v for k,v in mirror.items()), 'Monitor is still syncing'
        owner=row.pop('owner_id')
        if editor:
            assert owner==editor
        assert row['status']=='completed' and row['ingress_port']==443 and 8180<=row['worker_port']<=8187
        records[job]=dict(row, seconds=round(row['finished_at']-row['submitted_at'],3), executions=[], parked=[],
                          completed=[], calls=[], replies=[], ordering=[])
    prefix='am114-pool-test-' if trial else 'comfyui@'
    provider='am114-check-' if trial else 'am114-providers-'
    services=[prefix+str(p) for p in range(8180,8188)] + [provider+k for k in ('seedance','kling','wan','llm')]
    start=min(v['submitted_at'] for v in records.values())-3
    end=max(v['finished_at'] for v in records.values())+4
    command=['journalctl','--no-pager','-o','json','--output-fields=MESSAGE,_SYSTEMD_UNIT,_PID',
             '--since','@'+str(int(start)),'--until','@'+str(int(end)),'--grep','|'.join(ids)]
    for unit in services:
        command.extend(['-u',unit])
    for line in subprocess.check_output(command,text=True).splitlines():
        entry=json.loads(line)
        msg=entry['MESSAGE']
        if not isinstance(msg,str): continue
        parts=msg.split()
        if len(parts)<3:continue
        if parts[0] in ('pool_execute','pool_finished','pool_parked') and len(parts)>=4 and parts[3] in records:
            row=records[parts[3]]
            assert parts[2]==entry['_PID'] and entry['_SYSTEMD_UNIT']==prefix+parts[1]+'.service'
            key={'pool_execute':'executions','pool_finished':'completed','pool_parked':'parked'}[parts[0]]
            row[key].append([int(parts[1]),int(parts[2])])
        elif parts[0] in ('invoke','delivered') and parts[1] in records and re.fullmatch('[0-9:]{1,64}',parts[2]):
            row=records[parts[1]]
            unit=entry['_SYSTEMD_UNIT'].removeprefix(provider).removesuffix('.service')
            assert unit in ('seedance','kling','wan','llm')
            row['calls' if parts[0]=='invoke' else 'replies'].append([unit,parts[2]])
            row['ordering'].append((int(entry['__REALTIME_TIMESTAMP']),parts[0],unit,parts[2]))
    for job,row in records.items():
        rounds=row['wait_round'] or 0
        assert len(row['executions'])==rounds+1 and len(row['parked'])==rounds, 'Incomplete phase records'
        assert len(row['completed'])==1 and row['completed'][0][0]==row['worker_port']
        assert sorted(row['executions'])==sorted(row['parked']+row['completed'])
        assert sorted(row['calls'])==sorted(row['replies']) and len(row['calls'])==len({x[1] for x in row['calls']})
        row['ordering']=[list(r[1:]) for r in sorted(row['ordering'])]
    return records



def observe(job, editor, *, seconds=600, interval=0.5):
    """Sample this one job's ownership and 8191 mirror, without exporting any other ID."""
    import time
    if not (str(uuid.UUID(job,version=4))==job and editor and 0<seconds<=3600 and 0.25<=interval<=10):
        raise ValueError('Invalid observation scope')
    scheduler=sqlite3.connect('file:/var/lib/am114-jobs/scheduler.sqlite3?mode=ro',uri=True)
    report=sqlite3.connect('file:/var/lib/am114-monitor/monitor.sqlite3?mode=ro',uri=True)
    fields='status,wait_round,worker_port'
    previous=None
    last=0
    end=time.monotonic()+seconds
    try:
        while time.monotonic()<end:
            scheduler.execute('BEGIN')
            state=scheduler.execute(f'SELECT {fields} FROM scheduler_jobs WHERE prompt_id=? AND owner_id=?',
                                    (job,editor)).fetchone()
            workers=scheduler.execute('SELECT port,pid,active_prompt_id=? FROM scheduler_workers ORDER BY port',
                                      (job,)).fetchall()
            scheduler.rollback()
            if not state:
                raise ValueError('Acceptance job missing for this account')
            mirror=report.execute(f'SELECT {fields} FROM jobs WHERE prompt_id=? AND owner_id=?',(job,editor)).fetchone()
            active=[p for p,_,busy in workers if busy]
            key=(state,mirror,active)
            if previous!=key or time.monotonic()-last>=10:
                print(json.dumps(dict(at=time.time(),scheduler=state,monitor=mirror,active=active,
                                      pids={p:pid for p,pid,_ in workers})),flush=True)
                previous,last=key,time.monotonic()
            if state[0] not in ('queued','running','waiting') and state==mirror:
                return
            time.sleep(interval)
    finally:
        scheduler.close()
        report.close()
