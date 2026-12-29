"""Read-only bounded upload history and shared report calculations; no plugin imports."""
import contextlib
import json
import math
from pathlib import Path
import sqlite3
import time

def read_uploads(root, start, end, owner=None, port=None, limit=2000):
    records = {}
    partial = False
    for path in list(Path(root).glob('uploads-*.sqlite3'))[:64]:
        if port is not None and path.stem != f'uploads-{port}': continue
        try:
            with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.25)) as db:
                sql = 'SELECT data,updated FROM uploads WHERE at>=? AND at<=?'
                args = [start,end]
                if owner: sql += ' AND owner=?'; args.append(owner)
                sql += ' ORDER BY at DESC LIMIT ?'; args.append(limit+1)
                for index, (raw, updated) in enumerate(db.execute(sql,args)):
                    if index>=limit:
                        partial=True
                        break
                    row = json.loads(raw)
                    if row['stage'] in ('receiving','processing') and time.time()-updated>10:
                        row.update(stage='unknown_interrupted', success=None, body_rate_5s=None, body_rate_30s=None,
                                   file_rate_5s=None, stalled=False, error='process_or_observation_lost')
                    records[row['upload_id']] = row
            if len(records)>limit:
                records=dict(sorted(records.items(),key=lambda item:item[1]['started_at'],reverse=True)[:limit])
                partial=True
        except (sqlite3.Error, OSError, ValueError): partial = True
    for path in list(Path(root).glob('uploads-*.json'))[:64]:
        if port is not None and path.stem != f'uploads-{port}': continue
        try:
            if path.stat().st_size>8_000_000: partial=True; continue
            snapshot = json.loads(path.read_text(encoding='utf-8'))
            for row in snapshot['active']:
                if not (start<=row['started_at']<=end and (not owner or row['authenticated_user_id']==owner)): continue
                existing=records.get(row['upload_id'])
                if existing and existing['stage'] not in ('receiving','processing'): continue
                if time.time()-snapshot['at']>6:
                    if existing: continue
                    # A crash can occur between the atomic snapshot and SQLite commit.
                    row.update(stage='unknown_interrupted',success=None,body_rate_5s=None,body_rate_30s=None,
                               file_rate_5s=None,stalled=False,error='process_or_observation_lost')
                records[row['upload_id']]=row
            if len(records)>limit:
                records=dict(sorted(records.items(),key=lambda item:item[1]['started_at'],reverse=True)[:limit])
                partial=True
        except (OSError, ValueError, KeyError): partial=True
    rows = sorted(records.values(),key=lambda r:r['started_at'],reverse=True)
    return rows[:limit], partial or len(rows)>limit


def merge_archive(directory, live, partial, start, end, owner=None, port=None, limit=2000):
    """Read the monitor-only historical copy with the same query and global limit."""
    if not directory.is_dir():
        return live, partial
    archived, truncated = read_uploads(directory, start, end, owner, port, limit)
    rows = sorted(live + archived, key=lambda row: row['started_at'], reverse=True)
    return rows[:limit], partial or truncated or len(rows) > limit


def percentile(values, q):
    values=sorted(v for v in values if v is not None)
    return values[max(0,math.ceil(len(values)*q)-1)] if values else None


def report(rows,start,end):
    active=[r for r in rows if r['stage'] in ('receiving','processing')]
    done=[r for r in rows if r['success'] is not None]
    users=[]
    for uid in {r['authenticated_user_id'] for r in rows}:
        own=[r for r in rows if r['authenticated_user_id']==uid]
        finished=[r for r in own if r['success'] is not None]
        live=[r for r in active if r['authenticated_user_id']==uid]
        speeds=[r['file_average_bps'] for r in finished if r['success']]
        users.append({'user_id':uid,'username':own[0]['authenticated_username'],
            'files':sum(r.get('file_count') or 0 for r in finished if r['success']),
            'bytes':sum(r.get('file_bytes') or 0 for r in finished if r['success']),
            'current_uploads':len(live),'current_bps':sum(r.get('body_rate_5s') or 0 for r in live),
            'p50_bps':percentile(speeds,.5),'p10_bps':percentile(speeds,.1),
            'average_seconds':sum(r['duration_seconds'] for r in finished)/len(finished) if finished else None,
            'failure_ratio':sum(not r['success'] for r in finished)/len(finished) if finished else None,
            'slow_ratio':sum(r['slow'] for r in finished)/len(finished) if finished else None,
            'last_at':max(r['started_at'] for r in own),
            'last_bps':max(own,key=lambda r:r['started_at']).get('file_average_bps')})
    buckets={}
    # Throughput from byte deltas assigned to their sampled time interval, not
    # from a sum/mean of concurrent per-file average rates.
    grain=max(60, math.ceil((end-start)/240/60)*60)
    for r in rows:
        previous=(0,0)
        for point in r.get('curve',[]):
            elapsed,body=point[:2]
            left=r['started_at']+previous[0]; right=r['started_at']+elapsed
            delta=body-previous[1]
            if right>left:
                t=max(start,left)
                while t<min(end,right):
                    key=int(t//grain)*grain
                    stop=min(right,end,key+grain)
                    bucket=buckets.setdefault(key,{'at':key,'bytes':0,'ports':{}})
                    amount=delta*(stop-t)/(right-left)
                    bucket['bytes']+=amount
                    port=str(r['instance_port']); bucket['ports'][port]=bucket['ports'].get(port,0)+amount
                    t=stop
            previous=(elapsed,body)
    for b in buckets.values():
        width=min(end,b['at']+grain)-max(start,b['at'])
        b['bps']=b['bytes']/width if width>0 else None
        b['port_bps']={p:v/width for p,v in b['ports'].items()} if width>0 else {}
    for row in rows:
        key=int(row['started_at']//grain)*grain
        bucket=buckets.setdefault(key,{'at':key,'bytes':None,'bps':None,'port_bps':{}})
        bucket.setdefault('durations',[])
        for name in ('successes','failures','slow_count'): bucket.setdefault(name,0)
        if row['success'] is not None:
            bucket['successes']+=int(row['success'])
            bucket['failures']+=int(not row['success'])
            bucket['durations'].append(row['duration_seconds'])
        bucket['slow_count']+=int(row['slow'])
    for bucket in buckets.values():
        durations=bucket.pop('durations',[])
        bucket['duration_p50']=percentile(durations,.5)
        bucket['duration_p95']=percentile(durations,.95)
        events=[]
        for row in rows:
            left=max(row['started_at'],bucket['at'])
            right=min(row.get('handler_completed_at') or end,bucket['at']+grain)
            if right>left: events.extend(((left,1),(right,-1)))
        concurrent=peak=0
        for _,delta in sorted(events):
            concurrent+=delta;peak=max(peak,concurrent)
        bucket['concurrent_requests']=peak
        total=bucket.get('successes',0)+bucket.get('failures',0)
        bucket['failure_ratio']=bucket.get('failures',0)/total if total else None
    today=math.floor((time.time()+8*3600)/86400)*86400-8*3600
    recent=[r for r in done if r['started_at']>=time.time()-3600]
    recent_files=[r for r in recent if r['success'] and r.get('file_receive_seconds') and r.get('file_bytes') is not None]
    receive_seconds=sum(r['file_receive_seconds'] for r in recent_files)
    return {'active':active,'users':sorted(users,key=lambda r:r['bytes'],reverse=True),
        'overview':{'active_users':len({r['authenticated_user_id'] for r in active}),
            'active_requests':len(active),'active_files':sum(r.get('file_count') or 0 for r in active),
            'current_body_bps':sum(r.get('body_rate_5s') or 0 for r in active),
            'today_files':sum(r.get('file_count') or 0 for r in done if r['success'] and r['started_at']>=today),
            'today_bytes':sum(r.get('file_bytes') or 0 for r in done if r['success'] and r['started_at']>=today),
            'hour_slow':sum(r['slow'] for r in recent),'hour_failed':sum(not r['success'] for r in recent),
            'hour_p50_file_bps':percentile([r['file_average_bps'] for r in recent if r['success']],.5),
            'hour_weighted_file_bps':sum(r['file_bytes'] for r in recent_files)/receive_seconds if receive_seconds else None,
            'stalled':sum(r['stalled'] for r in active),
            'duration_p50':percentile([r['duration_seconds'] for r in done],.5),
            'duration_p95':percentile([r['duration_seconds'] for r in done],.95)},
        'trend':sorted(buckets.values(),key=lambda r:r['at']),
        'note':'吞吐按曲线字节增量与时间桶重叠估计；无曲线为未知。统计只包含当前筛选范围，最多2000条，partial=true时不代表全量。'}
