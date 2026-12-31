"""Durable handoff of authenticated employee task IDs to the 114 scheduler."""
import asyncio
from contextlib import closing
import logging
import sqlite3
import time

import aiohttp

from . import editor_identity, employee_jobs
from .canvas_tracking import BATCH, Tracker, observe
from .security import Denied
from .store import monitor_connection

LOG = logging.getLogger(__name__)
SOCKET = '/run/am114-dispatch/queue.sock'


def admin_limit(auth, uid):
    """Reuse the validated administrator projection only for the concurrency setting."""
    if not uid.startswith(editor_identity.PREFIX):
        return False
    try:
        current, record = editor_identity.editor_record(auth.store, auth.users_db, uid)
    except Denied:
        return False
    return current == uid and editor_identity.enabled(record['username'])


async def enqueue(job, uid, slot, exempt, path=SOCKET, *, source="web"):
    data = dict(job=job, owner=uid, slot=slot, exempt=exempt)
    if source != "web":
        data["source"] = source
    async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=path),
            timeout=aiohttp.ClientTimeout(total=4), cookie_jar=aiohttp.DummyCookieJar()) as client:
        async with client.post('http://localhost/enqueue', allow_redirects=False,
                json=data) as response:
            if response.status != 200 or not 0 < (response.content_length or 0) <= 128:
                return False
            return await response.json() == {'job': job}


class PoolTracker(Tracker):
    """canvas_pending is an outbox. The scheduler alone publishes jobs to the monitor."""
    def __init__(self, path, auth, *, read=observe, post=enqueue):
        super().__init__(path, read)
        self.auth = auth
        self.post = post
        employee_jobs.install(path)

    def reserve(self, prompt_id, uid, slot):
        # Only Web orders reach this method. API reservations hold the same policy
        # lock in employee.authorize. Never hold either lock during network I/O.
        if self.auth is None:  # standalone outbox, never mounted by staff_114
            return super().reserve(prompt_id, uid, slot)
        with self.auth.store.db(True) as db:
            if self.auth.store.policy(db)['maintenance_pause']:
                raise Denied('maintenance_paused', 423)
            super().reserve(prompt_id, uid, slot)

    def update(self, prompt_id, data, now):
        with closing(monitor_connection(self.path)) as db, db:
            if data['status'] in ('rejected', 'acknowledged'):
                state = 'accepted' if data['status']=='acknowledged' else (
                    'queue_full' if data.get('queue_full') else 'rejected')
                db.execute("UPDATE employee_jobs SET state=? WHERE prompt_id=? AND state IN ('processing','handoff')",
                           (state,prompt_id))
                db.execute('DELETE FROM canvas_pending WHERE prompt_id=?', (prompt_id,))
            elif data['status'] == 'missing':
                db.execute('UPDATE canvas_pending SET missing_since=coalesce(missing_since,?),due=? WHERE prompt_id=?',
                           (now, now+10, prompt_id))
                # Discard only the automatic handoff after the existing one-day window. Keep the
                # reservation forever. Never replay a graph, even if the client retries that ID.
                db.execute("""UPDATE employee_jobs SET state='unconfirmed_closed' WHERE prompt_id=?
                           AND state IN ('processing','handoff') AND NOT EXISTS (SELECT 1 FROM jobs WHERE prompt_id=?)
                           AND EXISTS (SELECT 1 FROM canvas_pending WHERE prompt_id=? AND missing_since<?)""",
                           (prompt_id,prompt_id,prompt_id,now-86400))
                db.execute('DELETE FROM canvas_pending WHERE prompt_id=? AND missing_since<?', (prompt_id, now-86400))
            else:
                db.execute("UPDATE employee_jobs SET state='handoff' WHERE prompt_id=? AND state='processing'", (prompt_id,))
                db.execute('UPDATE canvas_pending SET due=?,missing_since=NULL WHERE prompt_id=?', (now+5, prompt_id))

    def due(self):
        with closing(monitor_connection(self.path)) as db:
            return db.execute('SELECT prompt_id,owner_id,slot FROM canvas_pending WHERE due<=? ORDER BY due LIMIT ?',
                              (time.time(), BATCH)).fetchall()

    async def transfer(self, job, uid, slot, confirmed=False):
        try:
            if not confirmed:
                state = await self.read(slot, job)
                if not state:
                    return
                if state['status'] == 'missing':
                    await asyncio.to_thread(self.update, job, state, time.time())
                    return
            exempt = await asyncio.to_thread(admin_limit, self.auth, uid)
            api = await asyncio.to_thread(employee_jobs.is_api, self.path, job)
            if await self.post(job, uid, slot, exempt, **({'source':'api'} if api else {})):
                await asyncio.to_thread(self.update, job, {'status': 'acknowledged'}, time.time())
                return
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, sqlite3.Error, ValueError, RecursionError):
            pass
        # Only the ID handoff is repeatable. Never replay validation or a provider submission.
        LOG.warning('Scheduler acknowledgement pending for %s', job)

    async def submit(self, request, uid, slot, send):
        response = await super().submit(request, uid, slot, send)
        if response.status == 200:
            await self.transfer(request['canvas_prompt_id'], uid, slot, confirmed=True)
        return response

    async def poll(self):
        limit = asyncio.Semaphore(8)

        async def one(row):
            async with limit:
                await self.transfer(*row)
        await asyncio.gather(*(one(row) for row in await asyncio.to_thread(self.due)))
