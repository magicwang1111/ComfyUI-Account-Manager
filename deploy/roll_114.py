"""114 single-instance maintenance. Run as root after staging a verified git archive."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct
import subprocess as sp
import time
import uuid


def check(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def probe(slot):
    job, claim = str(uuid.uuid4()), uuid.uuid4().hex

    def call(op='', data=None):
        path = 'worker/'+op+'/'+job if op else 'state'
        args = ['runuser','-u','comfy114','--','curl','-fsS','--max-time','10',
                '--unix-socket',f'/run/am114-canvas-{slot}/editor.sock','-H','X-Claim: '+claim]
        if data is not None:
            args.extend(['--data-binary','@-'])
        return sp.check_output(args+['http://localhost/pool/'+path],input=data)

    def state():
        return json.loads(call())

    for _ in range(100):
        if Path(f'/run/am114-canvas-{slot}/editor.sock').is_socket():
            try:
                info = state()
                break
            except sp.CalledProcessError:
                pass
        time.sleep(1)
    else:
        raise RuntimeError('startup timeout')
    check(info['thread'] and info['phase']=='idle' and info['port']==8179+slot,'busy')
    graph = {'1':dict(class_type='EmptyImage', inputs=dict(width=64,height=64,batch_size=1,color=0)),
             '2':dict(class_type='SaveImage', inputs=dict(images=['1',0],filename_prefix='Probe'))}
    record = dict(job=job,graph=graph,outputs=['2'],created=int(time.time()*1000))
    data = json.dumps([record,[]]).encode()
    check(json.loads(call('execute',struct.pack('!I',len(data))+data))['job']==job,'accept')
    for _ in range(100):
        if state()['phase']=='finished':
            break
        time.sleep(.2)
    else:
        raise RuntimeError('execution timeout')
    try:
        raw = call('result')
        end = 4+struct.unpack('!I',raw[:4])[0]
        result, rows = json.loads(raw[4:end])
        check(result['job']==job and result['status']['status_str']=='success' and len(rows)==1
              and rows[0][0]=='output' and rows[0][2]==len(raw)-end and raw[end:].startswith(b'\x89PNG'), 'output')
    finally:
        call('release',b'')
    check(state()['phase']=='idle','release')
    print(info['port'],'PNG OK',flush=True)
    return info['pid']


def busy(db, port):
    return any(json.loads(v)[3]['home']==port-8179 or (a=='running' and p==port)
               for a,p,v in db.execute("select status,worker_port,payload from scheduler_jobs where status in ('queued','waiting','running')"))


def idle(db, port):
    root = Path(f'/var/lib/am114-canvas-{port-8179}')
    if busy(db,port) or (root/'executions/current.json').exists():
        return False
    with closing(sqlite3.connect((root/'pending.sqlite3').as_uri()+'?mode=ro', uri=True)) as q:
        return not q.execute('select 1 from pending where item is not null limit 1').fetchone()


def heartbeat(db, port):
    pid = int(sp.check_output(['systemctl','show',f'comfyui@{port}','-p','MainPID','--value'],timeout=10))
    for _ in range(15):
        if pid and db.execute('select 1 from scheduler_workers where port=? and pid=? '
                              'and active_prompt_id is null and last_heartbeat>?',
                              (port,pid,time.time()-10)).fetchone():
            return
        time.sleep(1)
    raise RuntimeError(f'No idle scheduler heartbeat for {port}')


def roll(db,port,maintenance=None,*,resume=False,verify=None,rollback=None):
    check(port in range(8180,8188),'invalid port')
    slot = port-8179
    unit = f'comfyui@{port}'
    with db:
        db.execute('BEGIN IMMEDIATE')
        held = bool(db.execute('select 1 from scheduler_draining_workers where port=?',(port,)).fetchone())
        check(held==resume,'unexpected drain state')
        check(not db.execute('select 1 from scheduler_draining_workers where port<>?',(port,)).fetchone(),
              'other maintenance')
        if not idle(db,port):
            print(port,'busy, skipped',flush=True)
            return False
        if not held:
            db.execute('insert into scheduler_draining_workers(port) values(?)',(port,))
    if not idle(db,port):
        if not held:
            with db:
                db.execute('delete from scheduler_draining_workers where port=?',(port,))
        return False

    def restart(switch, reverting):
        sp.run(['systemctl','stop',unit],check=True,timeout=125)
        if switch:
            switch(slot)
        sp.run(['systemctl','start',unit],check=True,timeout=125)
        pid = probe(slot)
        heartbeat(db,port)
        if verify:
            verify(pid, reverting)

    def release():
        with db:
            db.execute('delete from scheduler_draining_workers where port=?',(port,))

    try:
        restart(maintenance, False)
    except Exception:
        # Never restart over a new home job, an execution or a pending delivery.
        if rollback and idle(db,port):
            restart(rollback, True)
            release()
            print(port,'rollback verified, batch stopped',flush=True)
        raise
    release()
    return True


if __name__=='__main__':
    import fcntl
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('port',type=int,choices=range(8180,8188))
    parser.add_argument('--resume',action='store_true',help='recover an already drained instance')
    args = parser.parse_args()
    with open('/run/am114-roll.lock','a') as lock, open('/run/am114-pool-update.lock','a') as pool:
        for handle in (lock,pool):
            fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db = sqlite3.connect('/var/lib/am114-jobs/scheduler.sqlite3',timeout=10)
        if not roll(db,args.port,resume=args.resume):
            raise SystemExit(2)
