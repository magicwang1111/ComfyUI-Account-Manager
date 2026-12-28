"""Amounts are integer fen. No retries or provider network operations here."""
import hashlib
import json
import time
from datetime import datetime,timedelta,timezone

LIMITS=dict(pause_paid=False,paid_disabled=False,blocked_providers=[],blocked_nodes=[],prices={},
            paid_parallel=3,hour_fen=0,day_fen=0,month_fen=0,per_minute=5,queued=10,running=2,
            duplicate_seconds=0,admin_submit_only=False)
SCHEMA='''
CREATE TABLE IF NOT EXISTS spending(id TEXT PRIMARY KEY,uid TEXT,prompt TEXT,provider TEXT,
    estimated INTEGER, actual INTEGER, at REAL, active INTEGER);
CREATE INDEX IF NOT EXISTS spend_user ON spending(uid,at);
CREATE TABLE IF NOT EXISTS submissions(id TEXT PRIMARY KEY,uid TEXT,at REAL,fingerprint TEXT,port INTEGER);
CREATE INDEX IF NOT EXISTS submit_user ON submissions(uid,at);
'''


class Budget:
    def submission(self, queue, uid, item, port, admin):
        from . import Denied
        now=time.time()
        with self.db(True) as db:
            p=self.policy(db,uid)
            if p['disabled'] or ((p['mode']=='emergency' or p['admin_submit_only']) and not admin):
                raise Denied('submission_paused')
            nodes={n.get('class_type') for n in item[2].values() if isinstance(n,dict)}
            if nodes.intersection(p['blocked_nodes']):
                raise Denied('node_disabled')
            fingerprint=''
            if p['duplicate_seconds']:
                fingerprint=hashlib.sha256(json.dumps(item[2],sort_keys=True,default=str).encode()).hexdigest()
                if db.execute('SELECT 1 FROM submissions WHERE uid=? AND at>? AND fingerprint=?',
                              (uid,now-p['duplicate_seconds'],fingerprint)).fetchone():
                    raise Denied('duplicate_submission',429)
            if p['mode']!='observe':
                if db.execute('SELECT count(*) FROM submissions WHERE uid=? AND at>?',(uid,now-60)).fetchone()[0]>=p['per_minute']:
                    raise Denied('submission_rate',429)
                if queue.execute("SELECT count(*) FROM scheduler_jobs WHERE owner_id=? AND status='queued'",(uid,)).fetchone()[0]>=p['queued']:
                    raise Denied('queue_full',429)
            db.execute('INSERT INTO submissions VALUES(?,?,?,?,?)',(str(item[1]),uid,now,fingerprint,port))

    def can_run(self,uid,active):
        if not active:
            return True
        with self.db() as db:
            p=self.policy(db,uid)
            return p['mode']=='observe' or active<p['running']

    def reserve(self,call):
        from . import Denied
        uid,provider=call['owner_id'],call['provider']
        now=time.time()
        local=datetime.fromtimestamp(now,timezone(timedelta(hours=8)))
        day=local.replace(hour=0,minute=0,second=0,microsecond=0)
        with self.db(True) as db:
            p=self.policy(db,uid)
            price=p['prices'].get(provider)
            reason=''
            if not uid or p['disabled'] or p['pause_paid'] or p['paid_disabled'] or provider in p['blocked_providers']:
                reason='paid_paused'
            elif db.execute('SELECT 1 FROM spending WHERE id=?',(call['call_id'],)).fetchone():
                reason='already_reserved'
            elif p['mode']!='observe':
                if db.execute('SELECT count(*) FROM spending WHERE uid=? AND active=1',(uid,)).fetchone()[0]>=p['paid_parallel']:
                    reason='paid_concurrency'
                for limit,start in [('hour_fen',now-3600),('day_fen',day.timestamp()),('month_fen',day.replace(day=1).timestamp())]:
                    if not p[limit]:
                        continue
                    used,unknown=db.execute('''SELECT coalesce(sum(coalesce(actual,estimated)),0),
                        count(*)-count(coalesce(actual,estimated)) FROM spending WHERE uid=? AND (at>=? OR active=1)''',(uid,start)).fetchone()
                    if unknown or price is None or used+price>p[limit]:
                        reason='budget_'+limit
                        break
            if not reason:
                db.execute('INSERT INTO spending VALUES(?,?,?,?,?,NULL,?,1)',(call['call_id'],uid,call['prompt_id'],provider,price,now))
                return
            self.log(db,dict(ip='',peer='',port=0),reason,uid,provider)
        raise Denied(reason)

    def settled(self,key):
        with self.db(True) as db:
            db.execute('UPDATE spending SET active=0 WHERE id=?',(key,))
