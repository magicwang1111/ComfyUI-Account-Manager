"""Bounded administrative observations. These values never authorize a request."""
import itertools
import json
import os
import sqlite3
import time
import threading
from collections import Counter, OrderedDict, deque
from pathlib import Path

import psutil


METRICS = ('cpu','memory','disk','busy','psi','load','queued','running','workers','sample_ttl')
LIMITS = METRICS + ('recover','cpu_seconds','cpu_critical','io_seconds','io_critical','io_resume','short_recover')


def io_line(c):
    return min(c['io_resume'], .7*c['busy'])


def cpu_triggered(m,c):
    # Unversioned samples and configuration changes retain the immediate guard.
    return m['cpu'] >= c.get('cpu_critical',65) or (m['cpu'] >= c['cpu'] and (
        m.get('cpu_limit') != c['cpu'] or m.get('cpu_elapsed',0) >= c.get('cpu_seconds',3)))


def conditions(m, c, now):
    values = {**m, 'workers':m.get('idle')}
    if 'free' in m:
        values['disk'] = m['free'] - m.get('reserved',0)
    if 'at' in m:
        values['sample_ttl'] = now-m['at']
    hits = []
    for k in METRICS:
        value = values.get(k)
        if k=='cpu' and value is not None:
            if cpu_triggered(m,c):
                hits.append([k,round(value,3),c['cpu_critical'] if value>=c['cpu_critical'] else c['cpu']])
            continue
        low = k in ('memory','disk','workers')
        if value is not None and (value <= c[k] if low else value >= c[k]):
            hits.append([k,round(value,3),c[k]])
    return hits


def record(db, owner, code, now, m, c, request, missing, delay):
    bucket = int(now//60)
    old = db.execute('SELECT at,metrics FROM direct_denials WHERE owner=? AND code=? AND bucket=?',
                     (owner,code,bucket)).fetchone()
    prior = json.loads(old[1]) if old else {}
    previous = prior.get('diagnosis',{})
    snapshot = dict(m)
    age = round(now-m['at'],3) if 'at' in m else None
    info = dict(request, limits={k:c[k] for k in LIMITS}, hits=conditions(m,c,now),
                age=age, retry=delay, missing=missing if age is None else None)
    first = previous.get('first')
    if not first:
        first = dict(at=old[0] if old else now, metrics=prior if old else m,
                     request={} if old else request)
    peak = previous.get('peak',{})
    for k in ('cpu','busy','psi','load','read_rate','write_rate','queue_depth','memory'):
        if m.get(k) is not None:
            peak[k] = (min if k=='memory' else max)(peak.get(k,m[k]),m[k])
    snapshot['diagnosis'] = dict(info, first=first, peak=peak)
    db.execute('INSERT INTO direct_denials VALUES(?,?,?,?,1,?) ON CONFLICT(owner,code,bucket) '
               'DO UPDATE SET count=count+1,at=excluded.at,metrics=excluded.metrics',
               (owner,code,bucket,now,json.dumps(snapshot,separators=(',',':'),ensure_ascii=False)))
    if not old:
        db.execute('DELETE FROM direct_denials WHERE rowid IN (SELECT rowid FROM direct_denials '
                   'ORDER BY rowid DESC LIMIT -1 OFFSET 2000)')


class Trips:
    def __init__(self):
        self.disk = {}
        self.other = {}

    def capture(self, m, c, io, since, blocked, recovering):
        now = m['at']
        line = io_line(c)
        if not io:
            self.disk = {}
        else:
            d = self.disk
            d.setdefault('observed',now)
            tier=m.get('io_tier') or 'uncertain'
            required=min(c['recover'],c['short_recover']) if tier=='short' else c['recover']
            d.update(target=round(line,2),required=required,since=since,tier=tier)
            if m['busy'] >= c['busy']:
                d.setdefault('first',now)
                d.update(last=now,trigger=round(m['busy'],2),limit=c['busy'])
            if m['busy'] >= line:
                d.update(reset=now,why='磁盘忙碌率未低于恢复线')
            elif since == now and now!=d['observed'] and d.get('reset',0)<now-c['sample_ttl']:
                d.update(reset=now,why='采样中断或保护标志更新')
        if not blocked:
            self.other = {}
        else:
            o = self.other
            o.setdefault('first',now)
            o.update(required=c['recover'],since=recovering)
            hits = [v for v in conditions(m,c,now) if v[0] in ('cpu','memory','disk','psi','load')]
            if hits:
                o.update(last=now,hits=hits)
            if recovering is None:
                reset = [[key,round(m[key],2),round(c[key]*factor,2)] for key,factor in
                         [('cpu',.8),('busy',.7),('psi',.65)] if m[key]>=c[key]*factor]
                o.update(reset=now,criteria=hits or reset)
        return dict(disk=self.disk.copy(),other=self.other.copy())


def disk_rates(old, disk, seconds):
    result = {}
    for side in ('read','write'):
        def delta(field):
            key = side+'_'+field
            return max(0,getattr(disk,key)-getattr(old,key))
        count = delta('count')
        result[side+'_rate'] = round(delta('bytes')/seconds/2**20,3)
        result[side+'_iops'] = round(count/seconds,1)
        result[side+'_ms'] = round(delta('time')/count,2) if count else None
    return result


def media_activity(pid):
    # Only classify open writable descriptors on active workers. Do not walk media directories.
    found=set()
    with os.scandir(f'/proc/{pid}/fd') as entries:
        for fd in itertools.islice(entries,192):
            try:
                ext=Path(os.readlink(fd.path)).suffix.lower()
                if ext not in ('.png','.jpeg','.jpg','.webp','.mp4','.mov','.mkv','.webm'):
                    continue
                flags=Path(f'/proc/{pid}/fdinfo/{fd.name}').read_text().split('flags:',1)[1].split()[0]
                if int(flags,8) & os.O_ACCMODE:
                    found.add('图片' if ext in ('.png','.jpeg','.jpg','.webp') else '视频')
            except (OSError,IndexError,ValueError):
                continue
    return sorted(found)


class Telemetry:
    def __init__(self):
        self.window = deque(maxlen=61)
        self.trend = deque(maxlen=90)
        self.process_at = None
        self.previous = {}
        self.top = []
        self.disk = None
        self.partial = False
        self.media = {}

    def io(self, m, disk, tick, lines, weighted):
        m['iowait'] = getattr(psutil.cpu_times_percent(), 'iowait', None)
        m['psi_full'] = next((float(line.split()[1].split('=')[1]) for line in lines if line.startswith('full ')), None)
        if self.disk:
            old, ts, depth = self.disk
            if tick > ts:
                m.update(disk_rates(old,disk,tick-ts))
                if weighted is not None and depth is not None:
                    m['queue_depth'] = round(max(0,weighted-depth)/(1000*(tick-ts)),3)
        self.disk = disk,tick,weighted

    def history(self,m,c):
        now = m['at']
        self.window.append((now,m['busy'],int(m['busy']>=c['busy'])))
        minute = [(v,h) for ts,v,h in self.window if 0<=now-ts<60]
        recent = [v for ts,v,_ in self.window if 0<=now-ts<10]
        m.update(avg10=round(sum(recent)/len(recent),2),avg60=round(sum(v for v,_ in minute)/len(minute),2),
                 peak60=round(max(v for v,_ in minute),2),hot60=sum(h for _,h in minute),samples60=len(minute))
        bucket = int(now//10)*10
        if not self.trend or self.trend[-1][0]!=bucket:
            self.trend.append([bucket,0,0,0])
        row = self.trend[-1]
        row[1] = max(row[1],round(m['busy'],1))
        row[2] = max(row[2],round(m['psi'],1))
        row[3] = max(row[3],round(m['cpu'],1))
        while self.trend and bucket-self.trend[0][0]>=900:
            self.trend.popleft()

    def processes(self,now,workers):
        # Never export command lines, filenames or environment variables.
        if self.process_at is not None and 0<=now-self.process_at<5:
            return
        start=time.monotonic()
        current,rows={},[]
        self.media={}
        self.partial=False
        for index,proc in enumerate(psutil.process_iter()):
            if index>=1500 or time.monotonic()-start>.12:
                self.partial=True
                break
            try:
                with proc.oneshot():
                    pid=proc.pid
                    key=(pid,proc.create_time())
                    cpu=proc.cpu_times()
                    io=proc.io_counters()
                    values=(io.read_bytes,io.write_bytes,cpu.user+cpu.system)
                    current[key]=values
                    if workers.get(pid,{}).get('task'):
                        self.media[(pid,workers[pid]['task'])]=media_activity(pid)
                    if key not in self.previous:
                        continue
                    elapsed=now-self.process_at
                    if elapsed<=0:
                        continue
                    r,w,u=[max(0,x-y)/elapsed for x,y in zip(values,self.previous[key])]
                    if not (r or w or u or pid in workers):
                        continue
                    name=proc.name()[:36]
                    port=workers.get(pid,{}).get('port')
                    if name.startswith('python'):
                        args=proc.cmdline()[:10]
                        if any(arg.endswith('/direct_probe.py') for arg in args):
                            name='素材检查'
                        elif '--port' in args and 'main.py' in args:
                            port=int(args[args.index('--port')+1])
                    rows.append(dict(pid=pid,name=name,port=port,cpu=round(100*u,1),
                                     read=round(r/2**20,3),write=round(w/2**20,3)))
            except (psutil.Error,OSError,ValueError,IndexError):
                continue
        self.previous,self.process_at=current,now
        self.top=sorted(rows,key=lambda x:(x['read']+x['write'],x['cpu']),reverse=True)[:12]

    def report(self,now,workers):
        self.processes(now,{w['pid']:w for w in workers})
        tasks=[dict(w,media=self.media.get((w['pid'],w['task']),[])) for w in workers]
        return dict(top=self.top,workers=tasks,partial=self.partial,process_at=self.process_at,
                    trend=[r.copy() for r in self.trend])


def workers(db,now):
    try:
        rows=db.execute('SELECT w.pid,w.port,w.active_prompt_id,j.owner_id,r.inflight,r.write_kind,d.prompt_id '
                        'FROM scheduler_workers w LEFT JOIN scheduler_jobs j ON j.prompt_id=w.active_prompt_id '
                        'LEFT JOIN scheduler_disk_reservations r ON r.prompt_id=w.active_prompt_id '
                        'LEFT JOIN scheduler_direct d ON d.prompt_id=w.active_prompt_id '
                        'WHERE w.last_heartbeat>? ORDER BY w.port LIMIT 128',(now-60,))
        return [dict(pid=pid,port=port,task=task,owner=owner,inflight=size,stage=stage if size else None,direct=bool(direct))
                for pid,port,task,owner,size,stage,direct in rows]
    except sqlite3.OperationalError:
        return []  # Rolling upgrades can still have the previous reservation schema.


def health_files(folder,now):
    rows=[]
    if folder:
        for path in list(folder.glob('health-*.json'))[:128]:
            try:
                row=json.loads(path.read_bytes())
                if 0<=now-row['at']<20:
                    rows.append(row)
            except (OSError,ValueError,KeyError):
                continue
    return sorted(rows,key=lambda row:row['port'])


class WebActivity:
    """Bounded telemetry for verified editor reads and successful prompt responses."""
    def __init__(self):
        self.lock=threading.Lock()
        self.buckets=deque(maxlen=60)

    def add(self,at,owner,prompt_id=None):
        second=int(at)
        with self.lock:
            if not self.buckets or self.buckets[-1][0]!=second:
                self.buckets.append((second,{}))
            users=self.buckets[-1][1]
            if len(users)>=256 and owner not in users:
                return
            row=users.setdefault(owner,[0,set()])
            if prompt_id is None:
                row[0]+=1
            elif len(row[1])<256:
                row[1].add(prompt_id)

    def snapshot(self,now):
        result={}
        with self.lock:
            for second,users in self.buckets:
                if not 0<=int(now)-second<60:
                    continue
                for owner,(reads,tasks) in users.items():
                    entry=result.setdefault(owner,[0,set()])
                    entry[0]+=reads
                    entry[1].update(tasks)
        return {owner:[reads,len(tasks)] for owner,(reads,tasks) in result.items()}


def web_activity(health):
    totals={}
    for h in health:
        h.pop('sources',None)
        for owner,(reads,tasks) in h.pop('activity',{}).items():
            row=totals.setdefault(owner,dict(reads=0,tasks=0))
            row['reads']+=reads
            row['tasks']+=tasks
    return totals


class RequestSources:
    """Compact, port-local counts. Keep business requests separate from worker assignments."""
    def __init__(self):
        self.lock=threading.Lock()
        self.seconds=deque(maxlen=60)
        self.recent=deque(maxlen=12)
        self.jobs=OrderedDict()

    def observe(self,now,owner,channel,kind,prompt=None):
        with self.lock:
            stamp=int(now)
            if not self.seconds or self.seconds[-1][0]!=stamp:
                self.seconds.append((stamp,Counter()))
            self.seconds[-1][1][channel]+=1
            self.recent.append([stamp,owner,channel,kind])
            if prompt:
                self.jobs[prompt]=(owner,now)
                if len(self.jobs)>1024:
                    self.jobs.popitem(last=False)

    def snapshot(self,now,workers):
        with self.lock:
            counts=Counter()
            for second,values in self.seconds:
                if 0<=int(now)-second<60:
                    counts.update(values)
            jobs=[]
            for w in workers:
                source=self.jobs.get(w['task'])
                if source and source[0]==w['owner'] and 0<=now-source[1]<21600:
                    jobs.append(w['task'])
            return dict(counts=counts,recent=[r for r in reversed(self.recent) if 0<=int(now)-r[0]<60],web_jobs=jobs)


def instance_sources(folder,report,now):
    ports={}
    origins={}
    for h in health_files(folder,now):
        if 'sources' not in h or now-h['at']>12:
            continue
        data=h['sources']
        for prompt in data.pop('web_jobs',[]):
            origins[prompt]=h['port']
        ports[h['port']]=dict(data,pid=h['pid'],at=h['at'])
    tasks={}
    for w in report.get('workers',[]):
        prompt=w['task']
        if not prompt:
            continue
        if w.get('direct'):
            tasks[prompt]=dict(channel='api')
        elif prompt in origins:
            tasks[prompt]=dict(channel='web',port=origins[prompt])
    return dict(ports=ports,tasks=tasks,at=now)


def database_files(paths):
    """Read metadata only. Never request a checkpoint from the admin page."""
    import struct
    result = []
    for name, path in paths.items():
        path = Path(path)
        row = dict(name=name, size=None, wal=None, frames=None, pending=None)
        result.append(row)
        try:
            row['size'] = path.stat().st_size
            try:
                row['wal'] = Path(str(path)+'-wal').stat().st_size
            except FileNotFoundError:
                row['wal'] = 0
            if not row['wal']:
                continue
            # SQLite WAL-index v3007000, native endian. The duplicated header
            # must be stable. This is advisory and not used for admission.
            with open(str(path)+'-shm','rb', buffering=0) as handle:
                buf = handle.read(100)
            if (len(buf) == 100 and buf[:48] == buf[48:96] and buf[12] == 1
                    and struct.unpack_from('=I',buf)[0] == 3007000):
                frames = struct.unpack_from('=I',buf,16)[0]
                copied = struct.unpack_from('=I',buf,96)[0]
                if copied <= frames:
                    row.update(frames=frames, pending=frames-copied)
        except OSError:
            pass
    return result


def writer_report(root, now, paths):
    rows, active, ports = [], [], []
    for name in [*(f'worker-{p}' for p in range(8180,8188)), 'agent-sqlite']:
        try:
            with (Path(root)/(name+'.json')).open('rb') as handle:
                data = json.loads(handle.read(512*1024))
            if not 0 <= now-data['at'] < 20 or 'sqlite' not in data:
                continue
            if data['sqlite'] and not any('count60' in v for v in data['sqlite'].values()):
                continue
            port = int(data['port'])
            for op, stats in data['sqlite'].items():
                if 'count60' not in stats:
                    continue
                family = op.split('.')[0]
                db = {'port_leases':'leases','history_store':'history','agent_tasks':'agent'}.get(family,'scheduler')
                w, h = stats.get('wait_ms', {}), stats.get('writer_ms', {})
                rows.append(dict(port=port, db=db, op=op, count=stats['attempts'], minute=stats['count60'],
                                 five=stats['count300'], busy=stats['busy60'], busy5=stats['busy300'],
                                 retries=stats['retried_ok'], exhausted=stats['exhausted'],
                                 wait=[w.get(k) for k in ('p50','p95','p99','maximum')],
                                 held=[h.get(k) for k in ('p95','maximum')]))
            for item in data.get('sqlite_active', []):
                active.append(dict(port=port, op=item['operation'], phase=item['phase'], ms=item['elapsed_ms']))
            ports.append(port)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    rows.sort(key=lambda r: (-r['minute'], -r['five'], r['port'], r['op']))
    active.sort(key=lambda r:-r['ms'])
    return dict(ports=ports, operations=rows, active=active[:8], files=database_files(paths))
