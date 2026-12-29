"""Metadata-only canvas task accounting for the isolated employee gateway.

The first startup creates and verifies monitor.sqlite3.before-canvas-v1.bak
using SQLite's backup API. For full rollback stop staff AND monitor, retain the
current database and its WAL/SHM together, and restore the backup as a new
monitor.sqlite3 with no old sidecars. For normal code rollback prefer rollback()
with both services stopped: this leaves non-canvas jobs and newer samples intact.
"""
import asyncio
from contextlib import closing, suppress
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import uuid

import aiohttp
from aiohttp import web

from .diagnostics import diagnose
from .store import Store, monitor_connection

LOG = logging.getLogger(__name__)
TERMINAL = ('completed','cancelled','failed')
BATCH = 64


def include_canvas(source,path):
    """Join live counts without creating fake scheduler ports or instances."""
    if not Path(path).is_file():
        return
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=.25)) as db:
        db.row_factory=sqlite3.Row
        db.execute('BEGIN')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='canvas_pending'").fetchone():
            return
        counts=source.get('counts')
        if counts is not None:
            for state,count in db.execute('SELECT status,count(*) FROM jobs WHERE sequence=0 GROUP BY status'):
                counts[state]=counts.get(state,0)+count
        rows=db.execute("""SELECT prompt_id,owner_id,status,submitted_at,started_at,ingress_port,worker_port,
                request_source,wait_round,summary,reason_code FROM jobs WHERE sequence=0
                AND status IN ('running','queued','waiting') ORDER BY submitted_at LIMIT 129""").fetchall()
        if len(rows)>128:
            source['partial']=True
        source['jobs'].extend(dict(row) for row in rows[:128])


def install(path):
    path=Path(path)
    if not path.is_file() or path.is_symlink():
        raise ValueError('Existing monitor index required')
    with closing(sqlite3.connect(path,timeout=4)) as db:
        if db.execute("SELECT value FROM monitor_meta WHERE key='schema_version'").fetchone()!=('1',):
            raise ValueError('Unsupported monitor index')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='canvas_pending'").fetchone():
            return
        if db.execute('SELECT 1 FROM jobs WHERE sequence=0 LIMIT 1').fetchone():
            raise ValueError('Sequence zero already allocated')
        backup=path.with_name(path.name+'.before-canvas-v1.bak')
        # Preserve every prior backup even after a rollback and reinstall.
        if backup.exists():
            backup=path.with_name(backup.name+'.'+uuid.uuid4().hex)
        handle,tmp=tempfile.mkstemp(dir=path.parent,prefix='.canvas-backup-')
        os.close(handle)
        try:
            with closing(sqlite3.connect(tmp)) as out:
                db.backup(out,pages=1024)
                out.execute('PRAGMA journal_mode=DELETE')
                if out.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
                    raise sqlite3.DatabaseError('Canvas backup failed integrity check')
            os.link(tmp,backup)
        finally:
            os.unlink(tmp)
        db.executescript('''BEGIN IMMEDIATE;
            CREATE TABLE canvas_pending(prompt_id TEXT PRIMARY KEY,owner_id TEXT NOT NULL,
                slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 8),submitted REAL NOT NULL,
                due REAL NOT NULL,missing_since REAL);
            CREATE INDEX canvas_due ON canvas_pending(due);
            CREATE INDEX canvas_status ON jobs(status,submitted_at) WHERE sequence=0;
            COMMIT;''')


def rollback(path):
    """Offline selective rollback. Refuse to discard unsettled tasks."""
    with closing(monitor_connection(path)) as db,db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM canvas_pending LIMIT 1').fetchone():
            raise ValueError('Canvas jobs still unresolved')
        db.execute('DELETE FROM jobs WHERE sequence=0')
        db.execute('DROP INDEX canvas_status')
        db.execute('DROP TABLE canvas_pending')


def timestamp(ms,submitted,now):
    if type(ms) is int and int(submitted*1000)<=ms<=int((now+1)*1000):
        return max(submitted,ms/1000)


async def observe(slot,prompt_id):
    connector=aiohttp.UnixConnector(path=f'/run/am114-canvas-{slot}/editor.sock')
    async with aiohttp.ClientSession(connector=connector,timeout=aiohttp.ClientTimeout(total=2),
            auto_decompress=False,cookie_jar=aiohttp.DummyCookieJar()) as client:
        async with client.get('http://localhost/am114/job/'+prompt_id,allow_redirects=False,
                              headers={'Accept-Encoding':'identity'}) as response:
            if (response.status!=200 or response.content_type!='application/json' or
                    not response.content_length or response.content_length>512):
                return None
            data=await response.json()
            if (isinstance(data,dict) and data.get('id')==prompt_id and
                    data.get('status') in (*TERMINAL,'queued','running','missing')):
                return {k:data.get(k) for k in ('status','start_ms','end_ms')}


class Tracker:
    def __init__(self,path,read=observe):
        self.path=Path(path)
        self.read=read

    def reserve(self,prompt_id,uid,slot):
        now=time.time()
        with closing(monitor_connection(self.path)) as db,db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('INSERT INTO canvas_pending VALUES(?,?,?,?,?,NULL)',(prompt_id,uid,slot,now,now+5))

    def update(self,prompt_id,data,now):
        with closing(monitor_connection(self.path)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            item=db.execute('SELECT * FROM canvas_pending WHERE prompt_id=?',(prompt_id,)).fetchone()
            if not item:
                return
            prior=db.execute('SELECT * FROM jobs WHERE prompt_id=?',(prompt_id,)).fetchone()
            if prior and (prior['sequence']!=0 or prior['owner_id']!=item['owner_id']):
                raise sqlite3.IntegrityError('Task ownership changed')
            state=data.get('status') if data else None
            submitted=item['submitted']
            started=prior['started_at'] if prior else None
            finished=None
            if state=='rejected':
                if not prior:
                    db.execute('DELETE FROM canvas_pending WHERE prompt_id=?',(prompt_id,))
                return
            if state in ('missing',None):
                since=item['missing_since'] or now
                if now-since>86400:
                    if not prior or prior['status']=='worker_lost':
                        db.execute('DELETE FROM canvas_pending WHERE prompt_id=?',(prompt_id,))
                        return
                lost=now-since>=180
                db.execute('UPDATE canvas_pending SET due=?,missing_since=? WHERE prompt_id=?',
                           (now+(60 if lost else 5),since,prompt_id))
                if not prior or not lost or prior['status']=='worker_lost':
                    return
                state='worker_lost'
                # The actual end time is unknown; never report a fabricated duration.
            elif state in TERMINAL:
                started=timestamp(data.get('start_ms'),submitted,now)
                finished=timestamp(data.get('end_ms'),submitted,now)
                if started and finished and finished<started:
                    finished=None
                db.execute('DELETE FROM canvas_pending WHERE prompt_id=?',(prompt_id,))
            elif state in ('queued','running'):
                if state=='queued' and prior and prior['status']=='running':
                    return
                db.execute('UPDATE canvas_pending SET due=?,missing_since=NULL WHERE prompt_id=?',(now+1,prompt_id))
                if prior and prior['status']==state:
                    return
            else:
                return
            details=diagnose(state)
            details['diagnostic_source']=f"canvas.{item['slot']}.status"
            if state=='failed':
                details.update(message_state=None,summary='画布执行失败，未采集执行内容或报错原文。')
            elif state=='worker_lost':
                details.update(summary='画布实例连续三分钟未能确认任务状态，结果可能更新。')
            Store.upsert(db,[dict(prompt_id=prompt_id,owner_id=item['owner_id'],sequence=0,status=state,diagnostic=details,
                ingress_port=443,worker_port=None,request_source='web',submitted_at=submitted,
                started_at=started,finished_at=finished)],now)

    async def submit(self,request,uid,slot,send):
        prompt_id=str(uuid.uuid4())
        await asyncio.to_thread(self.reserve,prompt_id,uid,slot)
        request['canvas_prompt_id']=prompt_id
        try:
            response=await send()
        except web.HTTPClientError as exc:
            response=exc
        status=None
        if response.status==200:
            data=json.loads(response.body)
            if not isinstance(data,dict) or data.get('prompt_id')!=prompt_id:
                raise web.HTTPBadGateway()
            status='queued'
        elif 400<=response.status<500:
            status='rejected'
        if status:
            try:
                await asyncio.to_thread(self.update,prompt_id,{'status':status},time.time())
            except sqlite3.Error:
                # Reservation survives. A retry of a confirmed POST could duplicate work.
                LOG.warning('Canvas index update deferred')
        if isinstance(response,web.HTTPException):
            raise response
        return response

    def due(self):
        with closing(monitor_connection(self.path)) as db:
            return db.execute('SELECT slot,prompt_id FROM canvas_pending WHERE due<=? ORDER BY due LIMIT ?',
                              (time.time(),BATCH)).fetchall()

    async def poll(self):
        limit=asyncio.Semaphore(8)
        async def one(slot,prompt_id):
            async with limit:
                try:
                    result=await self.read(slot,prompt_id)
                except (aiohttp.ClientError,asyncio.TimeoutError,OSError,ValueError,RecursionError):
                    result=None
                await asyncio.to_thread(self.update,prompt_id,result,time.time())
        await asyncio.gather(*(one(*row) for row in await asyncio.to_thread(self.due)))

    async def run(self,app):
        await asyncio.to_thread(install,self.path)
        async def reconcile():
            while True:
                try:
                    await self.poll()
                except (sqlite3.Error,OSError):
                    LOG.warning('Canvas reconciliation deferred')
                await asyncio.sleep(1)
        task=asyncio.create_task(reconcile())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
