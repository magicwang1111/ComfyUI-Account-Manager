"""Control-plane account operations and a narrow Unix transport to worker policy."""
import asyncio
from functools import lru_cache
import json
import sqlite3
from pathlib import Path
from runpy import run_path
import uuid

import aiohttp
from aiohttp import web
from .auth import read_accounts
from .security.api_keys import revoke_all


@lru_cache(maxsize=1)
def account_store():
    # Importing utils.__init__ would initialize ComfyUI and worker signing keys.
    return run_path(str(Path(__file__).resolve().parents[1]/'utils/users_db.py'))['UsersDB']


def change_account(path, security, ctx, actor, data):
    import re
    users = account_store()(path)
    action, uid = data['action'], data.get('user_id')
    records = read_accounts(path, True)
    if not records.get(actor, {}).get('admin'):
        raise web.HTTPForbidden()
    if action == 'create_user':
        name = data.get('username')
        if not isinstance(name, str) or not re.fullmatch('[A-Za-z0-9_]{3,48}', name):
            raise ValueError('username')
        if any(r['username'].casefold() == name.casefold() for r in records.values()):
            raise ValueError('duplicate')
        uid = str(uuid.uuid4())
    elif not isinstance(uid, str) or uid not in records:
        raise ValueError('unknown user')
    if action != 'delete_user':
        value = data.get('password')
        if (not isinstance(value, str) or len(value) < 8 or len(value.encode()) > 72
                or not value.isprintable() or value.strip() != value or len(set(value)) < 4):
            raise ValueError('password')
    with security.db(True) as db:
        if action == 'create_user':
            users.add_user(uid, name, value, False)
        elif action == 'reset_password':
            users.update_account(uid, value)
            db.execute('DELETE FROM sessions WHERE uid=?', (uid,))
            db.execute('DELETE FROM challenges WHERE uid=?', (uid,))
        elif action == 'delete_user':
            if records[uid].get('admin') or records[uid]['username'] != data.get('username'):
                raise ValueError('protected account')
            if db.execute("SELECT 1 FROM enrollments WHERE uid=? AND state IN ('active','approved','pending')",(uid,)).fetchone():
                raise web.HTTPConflict(reason='Revoke enrolled devices first')
            users.update_account(uid)
            security.clear_user(db, uid)
            revoke_all(db, uid)
        else:
            raise ValueError('action')
        security.log(db, ctx, action, actor, uid)
    return uid


async def call(path, kind, payload):
    try:
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=path),
                timeout=aiohttp.ClientTimeout(total=10), auto_decompress=False) as session:
            async with session.post('http://localhost/'+kind, json=payload, allow_redirects=False) as response:
                if response.status == 400:
                    raise web.HTTPBadRequest(reason='Invalid policy')
                if response.status != 200:
                    raise web.HTTPServiceUnavailable(reason='Policy unavailable')
                limit = 32*1024*1024
                if response.content_length is None or response.content_length > limit:
                    raise web.HTTPBadGateway()
                return await response.json()
    except (OSError, asyncio.TimeoutError, aiohttp.ClientError, json.JSONDecodeError):
        raise web.HTTPServiceUnavailable(reason='Policy unavailable') from None


async def administer(state, actor, ctx, data):
    action = data.get('action')
    if state.gateway:
        from . import pool_panel
        if action == 'disconnect_workspace':
            accounts = await state.work(read_accounts, state.config.users)
            if not accounts.get(actor, {}).get('admin'):
                raise web.HTTPForbidden()
            await state.work(pool_panel.disconnect, state.security, accounts, actor, ctx, data)
            return web.json_response({'ok':True})
        if action in ('quota','release','cleanup') or (action == 'configure' and
                any(not k.startswith(('upload_', 'api_upload_')) for k in data.get('config', {}))):
            raise web.HTTPConflict(reason='Shared workspaces have no port leases')
    if action in ('create_user', 'reset_password', 'delete_user'):
        uid = await state.work(change_account, state.config.users, state.security, ctx, actor, data)
        change = {'action':'remove_limits','user_id':uid} if action == 'delete_user' else {'action':'read'}
    elif action in ('read','quota','release','concurrency','cleanup','direct','configure'):
        allowed = {'action','scope','user_id','max_active_ports','port','limit','clear','config'}
        if set(data)-allowed:
            raise ValueError('unknown policy fields')
        change = data
    else:
        raise ValueError('action')
    accounts = await state.work(read_accounts, state.config.users)
    roles = {uid:r['admin'] for uid,r in accounts.items()}
    if not roles.get(actor):
        raise web.HTTPForbidden()
    result = await call(state.policy_socket, 'policy', dict(actor=actor, roles=roles, change=change))
    # Never trust worker responses for account identities, privileges or names.
    if 'users' in result:
        limits = {r['id']: r.get('limit') for r in result['users']}
        result['users'] = [dict(id=uid,limit=limits.get(uid),**record) for uid,record in accounts.items()]
    if state.gateway:
        if (result.get('direct') or {}).get('employee_pool'):
            def switches():
                with state.security.db() as db:
                    p = state.security.policy(db)
                    return {k:p[k] for k in ('programmatic_api_enabled','employee_inflight','employee_submit',
                                             'maintenance_pause','pause_api_submit','web_submit')}
            result['direct']['security'] = await state.work(switches)
        if action == 'configure':
            await pool_panel.sync_settings(state)
        try:
            result['workspace_pool'] = await state.work(pool_panel.overview, state.security, accounts)
        except (OSError, sqlite3.Error):
            result['workspace_pool'] = {'unavailable': True}
    return web.json_response(result)
