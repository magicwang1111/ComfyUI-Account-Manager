"""Bounded administrative observations. These values never authorize a request."""
import json


LIMITS = ('cpu','memory','disk','busy','psi','load','queued','running','workers','sample_ttl','recover')


def conditions(m, c, now):
    values = {**m, 'workers':m.get('idle')}
    if 'free' in m:
        values['disk'] = m['free'] - m.get('reserved',0)
    if 'at' in m:
        values['sample_ttl'] = now-m['at']
    hits = []
    for k in LIMITS[:-1]:
        value = values.get(k)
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
        line = min(20, .7*c['busy'])
        if not io:
            self.disk = {}
        else:
            d = self.disk
            d.setdefault('observed',now)
            d.update(target=round(line,2),required=max(60,c['recover']),since=since)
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
