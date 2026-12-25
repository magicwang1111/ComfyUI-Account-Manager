"""Durable Agent tasks, independent of the ComfyUI execution queue."""

import hmac
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4


TERMINAL = {"completed", "failed", "cancelled", "recovery_required"}
ACTIVE = {"running", "delivering", "cancel_requested"}


class AgentTaskStore:
    def __init__(self, path, concurrency=4, per_user=2, pending_per_user=20):
        self.path = str(path)
        self.concurrency = max(1, int(concurrency))
        self.per_user = max(1, int(per_user))
        self.pending_per_user = max(1, int(pending_per_user))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS agent_tasks (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, submission_key TEXT NOT NULL,
                    job TEXT NOT NULL, state TEXT NOT NULL, created REAL NOT NULL,
                    updated REAL NOT NULL, lease TEXT, lease_until REAL NOT NULL DEFAULT 0,
                    checkpoint TEXT, result TEXT, error TEXT NOT NULL DEFAULT '',
                    UNIQUE(owner, submission_key));
                CREATE INDEX IF NOT EXISTS agent_due ON agent_tasks(state,lease_until);
                CREATE INDEX IF NOT EXISTS agent_active_owner ON agent_tasks(owner) WHERE lease IS NOT NULL;
                CREATE INDEX IF NOT EXISTS agent_owner_created ON agent_tasks(owner,created DESC,id DESC);
                CREATE INDEX IF NOT EXISTS agent_workflow_prompt
                    ON agent_tasks(json_extract(job,'$.workflow_prompt_id'));
                CREATE TABLE IF NOT EXISTS agent_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                    event TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS agent_events_task ON agent_events(task_id, seq);
                CREATE TABLE IF NOT EXISTS agent_children (
                    task_id TEXT NOT NULL, request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    prompt_id TEXT NOT NULL UNIQUE, response TEXT,
                    PRIMARY KEY(task_id, request_key));
            """)

    def connect(self):
        factory = sqlite3.Connection
        if __package__ and os.getenv('AM_SQLITE_METRICS', '1') == '1':
            from .sqlite_metrics import TimedConnection
            factory = TimedConnection
        db = sqlite3.connect(self.path, timeout=30, factory=factory)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def decode(row):
        if row is None:
            return None
        result = dict(row)
        for key in ("job", "checkpoint", "result"):
            result[key] = json.loads(result[key]) if result[key] else None
        return result

    def create(self, owner, submission_key, job, *, staged=False):
        now = time.time()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT * FROM agent_tasks WHERE owner=? AND submission_key=?",
                             (owner, submission_key)).fetchone()
            if old:
                return self.decode(old)
            count = db.execute("SELECT COUNT(*) FROM agent_tasks WHERE owner=? AND state NOT IN "
                               "('completed','failed','cancelled','recovery_required')", (owner,)).fetchone()[0]
            if count >= self.pending_per_user:
                raise ValueError("独立 Agent 待处理任务已达账户上限，请等待已有任务完成。")
            task_id = uuid4().hex
            db.execute("INSERT INTO agent_tasks(id,owner,submission_key,job,state,created,updated) "
                       "VALUES(?,?,?,?,?,?,?)", (task_id, owner, submission_key, json.dumps(job),
                                                 'staged' if staged else 'queued', now, now))
            return self.decode(db.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone())

    def get(self, task_id):
        with closing(self.connect()) as db:
            return self.decode(db.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone())

    def workflow_tasks(self, prompt_id=None):
        with closing(self.connect()) as db:
            query = "SELECT * FROM agent_tasks WHERE json_extract(job, '$.workflow_prompt_id') IS NOT NULL"
            args = ()
            if prompt_id is not None:
                query += " AND json_extract(job, '$.workflow_prompt_id')=?"
                args = (prompt_id,)
            else:
                query += " AND COALESCE(json_extract(job, '$.workflow_finished'), 0)=0"
            return [self.decode(row) for row in db.execute(query, args)]

    def activate_workflow(self, prompt_id, scheduler_database):
        """A stale reconcile pass cannot activate tasks from another claim."""
        with closing(self.connect()) as db, db:
            db.execute("ATTACH DATABASE ? AS scheduler", (str(scheduler_database),))
            return db.execute("""
                UPDATE agent_tasks SET state='queued',updated=?
                WHERE state='staged' AND json_extract(job, '$.workflow_prompt_id')=?
                  AND EXISTS (
                    SELECT 1 FROM scheduler.scheduler_jobs j
                    WHERE j.prompt_id=? AND j.owner_id=agent_tasks.owner AND j.status='waiting'
                      AND j.claim_id IS json_extract(agent_tasks.job, '$.workflow_claim_id')
                  )
            """, (time.time(), prompt_id, prompt_id)).rowcount

    def finish_workflow(self, prompt_id):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE agent_tasks SET job=json_set(job, '$.workflow_finished', 1) "
                       "WHERE json_extract(job, '$.workflow_prompt_id')=?", (prompt_id,))

    def summaries(self, owner, before=None):
        params = [owner]
        cursor = ''
        if before:
            cursor = ' AND (created,id)<(SELECT created,id FROM agent_tasks WHERE owner=? AND id=?)'
            params.extend((owner, before))
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute(
                'SELECT id,created,state,lease_until FROM agent_tasks WHERE owner=?' + cursor +
                ' ORDER BY created DESC,id DESC LIMIT 21', params)]

    def poll_snapshot(self, owner, task_id, after):
        # Read a consistent terminal state and final events without decoding the job or checkpoint.
        with closing(self.connect()) as db:
            db.execute('BEGIN')
            row = db.execute('SELECT id,owner,state,created,updated,lease_until,error,result, '
                             'checkpoint IS NOT NULL AS checkpoint FROM agent_tasks WHERE id=? AND owner=?',
                             (task_id, owner)).fetchone()
            if not row:
                return None
            ids = [r[0] for r in db.execute('SELECT prompt_id FROM agent_children WHERE task_id=?', (task_id,))]
            events = db.execute('SELECT seq,event FROM agent_events WHERE task_id=? AND seq>? ORDER BY seq LIMIT 200',
                                (task_id, after)).fetchall()
        task = dict(row)
        if task['result']:
            task['result'] = json.loads(task['result'])
        return task, ids, [{'seq': r['seq'], **json.loads(r['event'])} for r in events]

    def list(self, owner):
        with closing(self.connect()) as db:
            return [self.decode(row) for row in db.execute(
                "SELECT * FROM agent_tasks WHERE owner=? ORDER BY created DESC LIMIT 100", (owner,))]

    @staticmethod
    def saved_result(row):
        # A job directory can contain user files. Accept only this exact worker lease's output.
        try:
            path = Path(json.loads(row['job'])['job_dir']) / 'agent-worker-result.json'
            signature = path.with_suffix('.mac')
            if (path.is_symlink() or signature.is_symlink() or not path.is_file() or not signature.is_file()
                    or signature.stat().st_size != 32 or path.stat().st_size > 16 * 1024**2):
                return None
            data = path.read_bytes()
            expected = hmac.digest(row['lease'].encode(), row['id'].encode() + b'\0' + data, 'sha256')
            if not hmac.compare_digest(signature.read_bytes(), expected):
                return None
            result = json.loads(data)
            if (isinstance(result, dict) and result.get('status', 'completed') == 'completed'
                    and isinstance(result.get('route'), dict) and isinstance(result.get('text'), str)
                    and (result['text'].strip() or result.get('artifacts'))):
                return data.decode('utf-8')
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def expired_results(self, db, now):
        # Verify potentially large files before taking the writer. Only the same
        # expired lease may consume a result, and cancellation always wins.
        results = []
        for row in db.execute("SELECT id,job,lease FROM agent_tasks WHERE state='running' "
                              "AND lease_until<? AND lease IS NOT NULL AND checkpoint IS NULL", (now,)).fetchall():
            checkpoint = self.saved_result(row)
            if checkpoint:
                results.append((checkpoint, now, row['id'], row['lease'], now))
        return results

    def expire(self, db, now, results):
        if results:
            db.executemany("UPDATE agent_tasks SET checkpoint=?,state='queued',lease=NULL,updated=?,error='' "
                           "WHERE id=? AND lease=? AND state='running' AND checkpoint IS NULL AND lease_until<?", results)
        # Never replay an interrupted model/tool operation: it may already have charged money.
        db.execute("UPDATE agent_tasks SET state=CASE WHEN state='delivering' AND checkpoint IS NOT NULL THEN 'queued' "
                   "ELSE 'recovery_required' END, lease=NULL, updated=?, "
                   "error='执行服务失联；已保留产物和子任务，未自动重新生成。' "
                   "WHERE state IN ('running','delivering','cancel_requested') AND lease_until<?", (now, now))

    def claim(self):
        now = time.time()
        with closing(self.connect()) as db, db:
            if not db.execute("SELECT 1 FROM agent_tasks WHERE state='queued' OR "
                              "(state IN ('running','delivering','cancel_requested') AND lease_until<?) LIMIT 1",
                              (now,)).fetchone():
                return None
            results = self.expired_results(db, now)
            db.execute("BEGIN IMMEDIATE")
            self.expire(db, now, results)
            now = time.time()
            active = db.execute("SELECT COUNT(*) FROM agent_tasks WHERE lease IS NOT NULL").fetchone()[0]
            if active >= self.concurrency:
                return None
            row = db.execute("SELECT * FROM agent_tasks t WHERE state='queued' AND "
                             "(SELECT COUNT(*) FROM agent_tasks a WHERE a.owner=t.owner AND a.lease IS NOT NULL)<? "
                             "ORDER BY created LIMIT 1", (self.per_user,)).fetchone()
            if not row:
                return None
            lease = uuid4().hex
            state = 'delivering' if row['checkpoint'] else 'running'
            db.execute("UPDATE agent_tasks SET state=?,lease=?,lease_until=?,updated=?,error='' WHERE id=?",
                       (state, lease, now + 90, now, row['id']))
            return self.decode(db.execute("SELECT * FROM agent_tasks WHERE id=?", (row['id'],)).fetchone())

    def update(self, task_id, lease, *, events=(), checkpoint=None, state=None, result=None, error=""):
        encoded_events = [json.dumps(event) for event in events]
        checkpoint_json = json.dumps(checkpoint) if checkpoint is not None else None
        result_json = json.dumps(result) if result is not None else None
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = db.execute("SELECT state FROM agent_tasks WHERE id=? AND lease=? AND lease_until>=?",
                             (task_id, lease, now)).fetchone()
            if not row:
                raise ValueError("Agent 执行租约已失效。")
            if state is not None and state not in TERMINAL | {'delivering'}:
                raise ValueError("Invalid Agent state")
            target = state or row['state']
            if row['state'] == 'cancel_requested' and target in {'completed', 'delivering'}:
                target = 'cancelled'
            for event in encoded_events:
                db.execute("INSERT INTO agent_events(task_id,event) VALUES(?,?)", (task_id, event))
            db.execute("UPDATE agent_tasks SET state=?,updated=?,lease_until=?,lease=?, "
                       "checkpoint=COALESCE(?,checkpoint),result=COALESCE(?,result),error=? WHERE id=?",
                       (target, now, now + 90, None if target in TERMINAL else lease,
                        checkpoint_json, result_json, error[:1000], task_id))
            return target

    def cancel(self, task_id, owner):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE agent_tasks SET state=CASE WHEN state IN ('staged','queued') THEN 'cancelled' "
                       "ELSE 'cancel_requested' END,updated=? WHERE id=? AND owner=? "
                       "AND state IN ('staged','queued','running','delivering')", (time.time(), task_id, owner))

    def recover(self, task_id, owner):
        with closing(self.connect()) as db, db:
            now = time.time()
            results = self.expired_results(db, now)
            db.execute('BEGIN IMMEDIATE')
            self.expire(db, now, results)
            row = db.execute('SELECT * FROM agent_tasks WHERE id=? AND owner=?', (task_id, owner)).fetchone()
            if not row or row['state'] != 'recovery_required':
                raise ValueError('Only interrupted tasks can be recovered')
            job = json.loads(row['job'])
            if not row['checkpoint']:
                if not db.execute('SELECT 1 FROM agent_children WHERE task_id=?', (task_id,)).fetchone():
                    raise ValueError('No saved video task or delivery checkpoint; inspect the interrupted Agent manually')
                job['recovery_only'] = True
            db.execute("UPDATE agent_tasks SET state='queued',lease=NULL,error='',job=?,updated=? WHERE id=?",
                       (json.dumps(job), time.time(), task_id))

    def events(self, task_id, after=0):
        with closing(self.connect()) as db:
            return [{"seq": row['seq'], **json.loads(row['event'])} for row in db.execute(
                "SELECT * FROM agent_events WHERE task_id=? AND seq>? ORDER BY seq LIMIT 200", (task_id, after))]

    def children(self, task_id):
        with closing(self.connect()) as db:
            return [dict(row) for row in db.execute("SELECT * FROM agent_children WHERE task_id=?", (task_id,))]

    def reserve_child(self, task_id, key, fingerprint):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,lease_until FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
            if not row or row['state'] != 'running' or row['lease_until'] < time.time():
                raise ValueError("Agent task cannot submit new children")
            old = db.execute("SELECT * FROM agent_children WHERE task_id=? AND request_key=?", (task_id, key)).fetchone()
            if old:
                if old['fingerprint'] != fingerprint:
                    raise ValueError("Submission key reused with different workflow")
                return dict(old), False
            prompt_id = str(uuid4())
            db.execute("INSERT INTO agent_children VALUES(?,?,?,?,NULL)", (task_id, key, fingerprint, prompt_id))
            return {'prompt_id': prompt_id, 'response': None}, True

    def child_response(self, prompt_id, response):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE agent_children SET response=? WHERE prompt_id=?", (json.dumps(response), prompt_id))
