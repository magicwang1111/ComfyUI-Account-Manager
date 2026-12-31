"""A durable request reservation shares the canvas outbox writer transaction."""
from contextlib import closing
import hashlib
import json
import re
import sqlite3
import time
import uuid

from .security import Denied

SCHEMA = '''CREATE TABLE IF NOT EXISTS employee_jobs(
 uid TEXT NOT NULL, request_id TEXT NOT NULL, digest TEXT NOT NULL, prompt_id TEXT UNIQUE NOT NULL,
 key_tag TEXT NOT NULL, device_tag TEXT NOT NULL, created REAL NOT NULL, state TEXT NOT NULL,
 hits INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(uid,request_id));
 CREATE INDEX IF NOT EXISTS employee_recent ON employee_jobs(uid,created);
 CREATE TRIGGER IF NOT EXISTS employee_terminal_insert AFTER INSERT ON jobs
 WHEN NEW.status IN ('completed','failed','cancelled') BEGIN
 UPDATE employee_jobs SET state=NEW.status WHERE prompt_id=NEW.prompt_id AND uid=NEW.owner_id;
 END;
 CREATE TRIGGER IF NOT EXISTS employee_terminal_update AFTER UPDATE OF status ON jobs
 WHEN NEW.status IN ('completed','failed','cancelled') BEGIN
 UPDATE employee_jobs SET state=NEW.status WHERE prompt_id=NEW.prompt_id AND uid=NEW.owner_id;
 END;
'''
ID = r'[A-Za-z0-9_-][A-Za-z0-9_.:-]{0,127}'
JOIN = ''' FROM employee_jobs e LEFT JOIN jobs j ON j.prompt_id=e.prompt_id AND j.owner_id=e.uid '''
FIELDS = '''SELECT e.uid,e.request_id,e.prompt_id,e.created,e.key_tag,e.device_tag,e.hits,e.state,
 j.status,j.worker_port,j.started_at,j.finished_at,j.wait_round,j.disk_wait,j.node_id,j.node_type,
 j.reason_code,j.summary,j.suggestion,j.error_code,j.last_checked_at'''


def connect(path):
    db = sqlite3.connect(path, timeout=8)
    db.row_factory = sqlite3.Row
    return db


def install(path):
    with closing(connect(path)) as db:
        db.executescript(SCHEMA)


def check_id(rid):
    if not isinstance(rid,str) or not re.fullmatch(ID,rid) or 'am_live_' in rid.lower():
        raise Denied('invalid_request_id', 400)


def content_digest(body):
    encoded=json.dumps(body, sort_keys=True, allow_nan=False, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def check_limit(db,uid,limit):
    # Missing monitor evidence counts against the cap, including externally waiting orders.
    count = db.execute('SELECT count(*)'+JOIN+""" WHERE e.uid=? AND (j.status IS NOT NULL OR e.state NOT IN ('rejected','queue_full','completed','cancelled','failed','unconfirmed_closed')) AND
            (j.status IS NULL OR j.status NOT IN ('completed','failed','cancelled'))""", (uid,)).fetchone()[0]
    if count >= limit:
        raise Denied('api_inflight_limit', 429)


def reserve(path, identity, slot, rid, body, limit, *, digest=None):
    check_id(rid)
    uid = identity['uid']
    digest = digest or content_digest(body)
    with closing(connect(path)) as db, db:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT * FROM employee_jobs WHERE uid=? AND request_id=?', (uid,rid)).fetchone()
        if row:
            if row['digest'] != digest:
                raise Denied('idempotency_conflict', 409)
            db.execute('UPDATE employee_jobs SET hits=hits+1 WHERE prompt_id=?', (row['prompt_id'],))
            return row['prompt_id'], False
        check_limit(db,uid,limit)
        job, now = str(uuid.uuid4()), time.time()
        db.execute("INSERT INTO employee_jobs VALUES(?,?,?,?,?,?,?,'processing',0)",
                   (uid,rid,digest,job,identity['key'],identity['device'],now))
        db.execute('INSERT INTO canvas_pending VALUES(?,?,?,?,?,NULL)', (job,uid,slot,now,now+5))
        return job, True


def is_api(path, job):
    with closing(connect(path)) as db:
        return bool(db.execute('SELECT 1 FROM employee_jobs WHERE prompt_id=?', (job,)).fetchone())


def reconciliation(state,code):
    return state=='reconciliation_required' or state=='failed' and code in (
        None,'unknown','unconfirmed','received','persist','arkcreate','arkpoll','timeout','response','result')


def totals(path):
    # Count the whole persisted request index. The task table below is limited to recent entries.
    result=dict(queued=0,running=0,waiting=0,failed=0,reconciliation_required=0,hits=0)
    with closing(connect(path)) as db:
        for row in db.execute("""SELECT coalesce(j.status,e.state) AS phase,j.error_code,
                count(*) AS n,sum(e.hits) AS hits,sum(e.created<?) AS overdue"""+JOIN+
                ' GROUP BY phase,j.error_code',(time.time()-60,)):
            phase=row['phase']
            result['hits']+=row['hits']
            if phase in ('queued','running','waiting','failed'):
                result[phase]+=row['n']
            if phase in ('worker_lost','unconfirmed_closed') or reconciliation(phase,row['error_code']):
                result['reconciliation_required']+=row['n']
            elif phase in ('processing','handoff','accepted'):
                result['reconciliation_required']+=row['overdue']
    return result


def find(path, uid=None, *, rid=None, job=None, limit=100):
    args, where = [], []
    for name, value in [('uid',uid),('request_id',rid),('prompt_id',job)]:
        if value is not None:
            args.append(value)
            where.append('e.'+name+'=?')
    sql = FIELDS+JOIN+(' WHERE '+' AND '.join(where) if where else '')+' ORDER BY e.created DESC LIMIT ?'
    with closing(connect(path)) as db:
        rows = [dict(row) for row in db.execute(sql, (*args,limit))]
    for row in rows:
        state = row['status'] or row['state']
        if (state in ('processing','handoff','accepted') and time.time()-row['created']>60
                or state in ('worker_lost','unconfirmed_closed')):
            state='reconciliation_required'
        row['detail_status'] = ('waiting_external' if state=='waiting' else 'waiting_disk' if row['disk_wait'] and
                                state=='queued' else 'resuming' if row['wait_round'] and state=='queued' else state)
        row['cancellable'] = state=='queued' and not row['wait_round'] and not row['started_at']
        row['reconciliation_required']=reconciliation(row['detail_status'],row['error_code'])
        row['source'] = 'api'
        started=row['started_at']
        end=row['finished_at'] or time.time()
        row['elapsed_seconds']=round(max(0,end-row['created']),3)
        row['initial_queue_seconds']=round(max(0,started-row['created']),3) if started and not row['wait_round'] else None
    return rows


def lookup(path, uid, rid):
    check_id(rid)
    rows = find(path,uid,rid=rid)
    if not rows:
        raise Denied('request_not_found', 404)
    row = rows[0]
    known = row['state'] in ('handoff','accepted','completed','failed','cancelled') or row['status'] is not None
    return dict(request_id=rid, prompt_id=row['prompt_id'] if known else None,
                state='accepted' if known else row['detail_status'], reconciliation_required=row['reconciliation_required'],
                detail_status=row['detail_status'], retryable=False)
