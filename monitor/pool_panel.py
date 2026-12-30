"""114 shared workspaces, active employee sessions and upload sampler state."""
import asyncio
from contextlib import closing
import json
import logging
import sqlite3
import time

from aiohttp import web

from . import canvas_accounts
from .connection_storage import atomic_json
from .reports import account_display


# The account's persistent home is independent of the job's execution worker.
def homes():
    with closing(sqlite3.connect(canvas_accounts.SLOTS.as_uri()+'?mode=ro', uri=True, timeout=1)) as db:
        return {uid: 8179+slot for uid,slot in db.execute('SELECT uid,slot FROM workspaces')
                if type(slot) is int and slot in canvas_accounts.POOL}


STAFF = "admin=0 AND program=0 AND ports='443' AND until>?"


def overview(security, accounts):
    now = time.time()
    assigned = homes()
    with security.db() as db:
        sessions = {uid:(count,last,created) for uid,count,last,created in db.execute(
            f'SELECT uid,count(*),max(last),max(created) FROM sessions WHERE {STAFF} GROUP BY uid', (now,))}
        events = [dict(row) for row in db.execute(
            "SELECT at,name AS actor,detail AS user_id FROM events WHERE kind='disconnect_workspace' ORDER BY id DESC LIMIT 50")]
    rows = []
    for uid in sorted(set(assigned) | set(sessions) | {k for k,v in accounts.items() if not v['admin']}):
        username = account_display(uid, accounts)
        if not username:
            continue
        count,last,created = sessions.get(uid, (0,None,None))
        status = 'offline' if not count else 'online' if now-last <= 300 else 'idle'
        rows.append(dict(user_id=uid, username=username, port=assigned.get(uid), sessions=count,
                         last=last, created=created, status=status))
    rows.sort(key=lambda r: (r['port'] is None, r['port'], -(r['last'] or 0), r['username']))
    return dict(ports=list(range(8180,8188)), rows=rows, events=events, at=now)


def disconnect(security, accounts, actor, ctx, data):
    uid = data.get('user_id')
    if (set(data) != {'action','user_id','port','created'} or not isinstance(uid,str)
            or not account_display(uid, accounts) or accounts.get(uid,{}).get('admin')
            or type(data['port']) is not int or type(data['created']) not in (float,int)):
        raise web.HTTPBadRequest()
    if homes().get(uid) != data['port']:
        raise web.HTTPConflict(reason='Workspace changed')
    # A stale confirmation must never evict a subsequent login. Keep routing and jobs intact.
    with security.db(True) as db:
        args = (time.time(), uid)
        latest = db.execute(f'SELECT max(created) FROM sessions WHERE {STAFF} AND uid=?',args).fetchone()[0]
        if latest != data['created']:
            raise web.HTTPConflict(reason='Session changed')
        db.execute(f'DELETE FROM authenticated WHERE sid IN (SELECT id FROM sessions WHERE {STAFF} AND uid=?)',args)
        db.execute(f'DELETE FROM sessions WHERE {STAFF} AND uid=?',args)
        security.log(db, ctx, 'disconnect_workspace', actor, uid)


def health(root):
    try:
        info = json.loads((root/'health.json').read_bytes())
        current = 0 <= time.time()-info['at'] < 12
        return dict(online=current, enabled=info['enabled'], failures=info['failures'], dropped=info['dropped'])
    except (OSError, ValueError, KeyError, TypeError):
        return dict(online=False, enabled=None, failures=None, dropped=None)


async def sync_settings(state):
    # Staff cannot reach the policy socket. Publish only validated upload settings.
    from .local_policy import call
    async with state.settings_lock:
        values = await call(state.policy_socket, 'upload_config', {})
        if values != state.upload_settings or not (state.gateway/'settings.json').exists():
            await state.work(atomic_json, state.gateway/'settings.json', values)
            state.upload_settings = dict(values)


async def relay(state):
    while not state.stopping.is_set():
        try:
            await sync_settings(state)
        except (web.HTTPException, OSError):
            logging.warning('Gateway upload settings unavailable')
        try:
            await asyncio.wait_for(state.stopping.wait(), 30)
        except asyncio.TimeoutError:
            pass
