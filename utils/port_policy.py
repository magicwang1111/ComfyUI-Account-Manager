"""Account business API and frontend admission; independent of monitor permissions."""
import asyncio
import json
import os
import secrets
import sqlite3
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from .port_leases import PortLeases
from .validate import validate_password, validate_username
from .sanitizer import Sanitizer
from ..monitor.admin_bridge import bridge_path, verify as verify_bridge


UI = Path(__file__).parents[1] / 'account-manager-web'


def same_origin(request):
    origin = request.headers.get('Origin')
    # All browser mutations require a custom header and matching origin. Bearer API
    # clients may omit Origin (a cross-site form cannot supply Authorization).
    if request.headers.get('X-AM-Action') != '1': raise web.HTTPForbidden(reason='CSRF header required')
    if origin:
        if urlsplit(origin).netloc != request.host or urlsplit(origin).scheme not in ('http', 'https'):
            raise web.HTTPForbidden(reason='Origin mismatch')
    elif not request.headers.get('Authorization', '').startswith('Bearer '):
        raise web.HTTPForbidden(reason='Origin required')


async def small_json(request):
    try:
        raw = await asyncio.wait_for(request.content.readexactly(16385), timeout=10)
    except asyncio.IncompleteReadError as exc: raw = exc.partial
    except TimeoutError: raise web.HTTPRequestTimeout()
    if len(raw) > 16384: raise web.HTTPBadRequest(reason='Body too large')
    try:
        data = json.loads(raw)
        if not isinstance(data, dict): raise ValueError()
        return data
    except (ValueError, UnicodeError): raise web.HTTPBadRequest(reason='Invalid JSON')


class PortPolicy:
    def __init__(self, store, port, users, is_admin, scheduler=None):
        self.scheduler = scheduler
        self.store, self.port, self.users, self.is_admin = store, int(port), users, is_admin
        self.confirmed = OrderedDict()
        self.disabled = os.getenv('AM_PORT_LIMIT_DISABLED') == '1'
        self.last_enabled = store.defaults['port_limit_enabled']
        self.last_mode = store.defaults['port_limit_mode']
        self.last_managed = self.port in store.defaults['frontend_ports']

    async def start(self, app):
        try:
            await asyncio.to_thread(self.store.initialize)
            await asyncio.to_thread(self.initialize_bridge)
        except (OSError, sqlite3.Error): pass  # Admin and trusted task paths remain usable.

    def initialize_bridge(self):
        if 'AM_CREDENTIALS_DIRECTORY' in os.environ:
            return  # Only the external credential administrator can provision this key.
        path=self.store.path.parent/'admin_bridge.key'
        try: descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        except FileExistsError: return
        with os.fdopen(descriptor,'wb') as handle: handle.write(secrets.token_bytes(32))

    async def bridge(self, request):
        data=await small_json(request)
        try:
            key=await asyncio.to_thread(bridge_path(self.store.path.parent/'admin_bridge.key').read_bytes)
            if len(key)!=32: raise ValueError('bridge_key')
            envelope=verify_bridge(key,data)
            if not self.is_admin(envelope['actor']): raise ValueError('administrator_required')
            await asyncio.to_thread(self.store.consume_bridge_nonce,envelope['nonce'])
        except ValueError: raise web.HTTPForbidden(reason='Invalid administration delegation')
        except (OSError,sqlite3.Error): raise web.HTTPServiceUnavailable(reason='Administration unavailable')
        return await self.admin_result(envelope['actor'],envelope['action'])

    async def admission(self, request):
        user = request['user_id']
        admin = self.is_admin(user)
        if self.disabled: return {'allowed': True}
        try:
            result = await asyncio.to_thread(self.store.check, user, self.port, admin)
            self.last_enabled, self.last_mode, self.last_managed = result['enabled'], result['mode'], result['managed']
            if result['allowed']:
                self.confirmed[user] = time.monotonic()
                self.confirmed.move_to_end(user)
                while len(self.confirmed) > 4096: self.confirmed.popitem(last=False)
            else: self.confirmed.pop(user, None)
            return result
        except (sqlite3.Error, OSError, ValueError, TypeError):
            if (admin or not self.last_enabled or not self.last_managed or self.last_mode=='observe'
                    or time.monotonic()-self.confirmed.get(user, -1e20) < 300):
                return {'allowed': True, 'degraded': True}
            return {'allowed': False, 'error': 'PORT_POLICY_UNAVAILABLE', 'requested_port': self.port,
                    'active_ports': [], 'max_active_ports': None, 'can_switch': False}

    def denied(self, request, result):
        status = 503 if result['error'] == 'PORT_POLICY_UNAVAILABLE' else 409
        if request.path == '/' and request.method == 'GET':
            return web.Response(text=(UI/'port-limit.html').read_text(encoding='utf-8'),
                                content_type='text/html', status=status, headers={'Cache-Control':'no-store'})
        return web.json_response(result, status=status, headers={'Cache-Control':'no-store'})

    def middleware(self):
        @web.middleware
        async def policy(request, handler):
            path = request.path.removeprefix('/api')
            if not request.get('user_id') or request.get('am_trusted_service'):
                return await handler(request)
            # Read-only result access never acquires or extends a frontend lease.
            result_read = request.method in ('GET', 'HEAD') and (
                path in ('/view', '/vhs/viewvideo', '/queue', '/history', '/jobs')
                or path.startswith(('/history/', '/jobs/', '/account-manager/agent-tasks/'))
                or request.path == '/api/assets' or request.path.startswith('/api/assets/'))
            # Control/recovery APIs have their existing ownership checks and do not
            # initialize a frontend. Signed internal requests arrive here validated.
            control = path in ('/interrupt',) or path.startswith('/account_manager/delivery-retry/')
            if result_read or control or path.startswith(('/am/access', '/am/uploads', '/am/admin')):
                return await handler(request)
            result = await self.admission(request)
            if not result['allowed']: return self.denied(request, result)
            request['am_port_policy'] = result
            return await handler(request)
        return policy

    async def session(self, request):
        if not request.get('user_id'): raise web.HTTPUnauthorized()
        try:
            result = await asyncio.to_thread(self.store.status, request['user_id'], self.port, self.is_admin(request['user_id']))
        except (sqlite3.Error, OSError, ValueError, TypeError):
            return web.json_response({'error':'PORT_POLICY_UNAVAILABLE'}, status=503)
        return web.json_response(result, headers={'Cache-Control':'no-store'})

    async def action(self, request):
        if not request.get('user_id'): raise web.HTTPUnauthorized()
        same_origin(request)
        data = await small_json(request)
        user = request['user_id']
        try:
            if data.get('action') == 'switch':
                ports = data.get('release_ports', [])
                if not isinstance(ports, list) or len(ports)>64 or any(type(p) is not int for p in ports): raise ValueError('release_ports')
                result = await asyncio.to_thread(self.store.check, user, self.port, self.is_admin(user), True, True, ports)
                return web.json_response(result, status=200 if result['allowed'] else 409)
            if data.get('action') == 'release' and type(data.get('port')) is int:
                await asyncio.to_thread(self.store.release, user, data['port'], user)
                self.confirmed.pop(user, None)
                return web.json_response({'ok':True})
            raise ValueError('action')
        except ValueError as exc: raise web.HTTPBadRequest(reason=str(exc))
        except (sqlite3.Error, OSError): raise web.HTTPServiceUnavailable(reason='PORT_POLICY_UNAVAILABLE')

    async def heartbeat(self, request):
        if not request.get('user_id'): raise web.HTTPUnauthorized()
        result = await self.admission(request)
        if not result['allowed']: return self.denied(request, result)
        if self.connection_monitor is not None:
            response = await self.connection_monitor.heartbeat(request)
            data = json.loads(response.body)
        else:
            await small_json(request)
            data = {'enabled': True}
        data['interval'] = result.get('heartbeat_interval_seconds', 60)
        data['port_policy'] = result
        if self.scheduler:
            try:
                data['cpu_limit_seconds'] = await asyncio.to_thread(
                    self.scheduler.cpu_limit_seconds, request['user_id'])
            except sqlite3.Error:
                pass  # Advisory only. Admission must survive a busy scheduler.
        return web.json_response(data)

    async def limited(self, request):
        if not request.get('user_id'): raise web.HTTPUnauthorized()
        return web.FileResponse(UI/'port-limit.html', headers={'Cache-Control':'no-store'})

    def require_admin(self, request):
        if not request.get('user_id') or not self.is_admin(request['user_id']): raise web.HTTPForbidden()

    async def admin(self, request):
        self.require_admin(request)
        data={'action':'read'}
        if request.method == 'POST':
            same_origin(request)
            data = await small_json(request)
        return await self.admin_result(request['user_id'],data)

    def manage_account(self, actor, data):
        action = data['action']
        uid = data.get('user_id')
        if action == 'create_user':
            username = data['username']
            if not isinstance(username, str) or not validate_username(username)[0] or username != username.strip():
                raise ValueError('Invalid username')
            uid = str(uuid.uuid4())
        else:
            if not isinstance(uid, str) or not uid or not self.users.get_user(user_id=uid)[0]:
                raise ValueError('Unknown account')
        if action in ('create_user', 'reset_password'):
            password = data['password']
            if (not isinstance(password, str) or not validate_password(password)[0]
                    or len(password.encode()) > 72 or Sanitizer.sanitize_input(password) != password):
                raise ValueError('Invalid password')
            if action == 'create_user':
                self.users.add_user(uid, username, password, False)
            else:
                self.users.update_account(uid, password)
        elif action == 'delete_user':
            if uid == actor or self.is_admin(uid):
                raise ValueError('Cannot delete administrator')
            if data.get('username') != self.users.get_user(user_id=uid)[1].get('username'):
                raise ValueError('Confirm account name')
            self.users.update_account(uid)
            if self.scheduler:
                self.scheduler.set_user_limit(uid, None)
        elif action == 'concurrency':
            if not self.scheduler:
                raise ValueError('Scheduler disabled')
            self.scheduler.set_user_limit(uid, data['limit'])
        with self.store.connect(True) as db:
            if action == 'delete_user':
                db.execute('DELETE FROM leases WHERE user_id=?', (uid,))
                db.execute('DELETE FROM quotas WHERE user_id=?', (uid,))
            self.store.event(db, actor, uid, None, action, data['limit'] if action == 'concurrency' else None)

    async def admin_result(self, actor, data):
        if data.get('action')=='read' and data.get('scope')=='instance_sources':
            if not hasattr(self,'resource_gate'):
                return web.json_response({'ports':{},'tasks':{}})
            return web.json_response(await asyncio.to_thread(self.resource_gate.instance_sources))
        if data.get('action')!='read':
            try:
                action = data.get('action')
                if action in ('create_user', 'reset_password', 'delete_user', 'concurrency'):
                    await asyncio.to_thread(self.manage_account, actor, data)
                elif action == 'direct' and hasattr(self, 'resource_gate'):
                    owner = data.get('user_id', '')
                    if not isinstance(owner, str) or (owner and (not self.users.get_user(user_id=owner)[0] or self.is_admin(owner))):
                        raise ValueError('user_id')
                    await asyncio.to_thread(self.resource_gate.configure, actor, owner, data['config'], data.get('clear') is True)
                elif action == 'configure':
                    if not isinstance(data['config'], dict):
                        raise ValueError('config')
                    if hasattr(self, 'resource_gate') and data['config'].get('api_upload_interval_seconds',60) < 60:
                        raise ValueError('api_upload_interval_seconds')
                    await asyncio.to_thread(self.store.configure, data['config'], actor)
                elif action in ('quota', 'release'):
                    user = data.get('user_id')
                    if not self.users.get_user(user_id=user)[0]: raise ValueError('Unknown account')
                    if action == 'quota': await asyncio.to_thread(self.store.quota, user, data.get('max_active_ports'), actor)
                    else:
                        if type(data.get('port')) is not int: raise ValueError('port')
                        await asyncio.to_thread(self.store.release, user, data['port'], actor, 'admin')
                elif action == 'cleanup': await asyncio.to_thread(self.store.cleanup, actor)
                else: raise ValueError('action')
            except (ValueError, KeyError, TypeError) as exc: raise web.HTTPBadRequest(reason=str(exc))
            except (sqlite3.Error, OSError): raise web.HTTPServiceUnavailable(reason='PORT_POLICY_UNAVAILABLE')
        try:
            result = await asyncio.to_thread(self.store.overview)
            if hasattr(self, 'resource_gate'):
                try:
                    result['direct'] = await asyncio.to_thread(self.resource_gate.overview)
                except (sqlite3.Error, OSError, ValueError):
                    result['direct'] = None
            limits = await asyncio.to_thread(self.scheduler.user_limits) if self.scheduler else {}
            result['scheduler_defaults'] = {
                'default': self.scheduler.max_concurrent_jobs_per_user,
                'resources': self.scheduler.resource_concurrency_limits,
                'admin': self.scheduler.admin_concurrency_limit,
                'dynamic_concurrency': self.scheduler.dynamic.settings(),
            } if self.scheduler else None
        except (sqlite3.Error, OSError): raise web.HTTPServiceUnavailable(reason='PORT_POLICY_UNAVAILABLE')
        result['users'] = [{'id': uid, 'username': value['username'], 'admin': bool(value.get('admin')), 'limit': limits.get(uid)}
                           for uid, value in self.users.load_users().items()]
        result['emergency_disabled'] = self.disabled
        return web.json_response(result, headers={'Cache-Control':'no-store'})

    async def page(self, request):
        self.require_admin(request)
        return web.FileResponse(UI/'administration.html', headers={'Cache-Control':'no-store'})

    async def asset(self, request):
        # The denial UI script contains no user data; protected admin assets do.
        name = request.match_info['name']
        if name not in ('port-limit.js', 'administration.js', 'administration.css'): raise web.HTTPNotFound()
        if name != 'port-limit.js': self.require_admin(request)
        return web.FileResponse(UI/name)

    def install(self, app):
        self.connection_monitor = None
        app.on_startup.append(self.start)
        app.middlewares.append(self.middleware())
        app.router.add_get('/am/access', self.session)
        app.router.add_post('/am/access', self.action)
        app.router.add_post('/am/access/heartbeat', self.heartbeat)
        app.router.add_get('/am/access/limited', self.limited)
        app.router.add_get('/am/admin', self.page)
        app.router.add_get('/am/admin/config', self.admin)
        app.router.add_post('/am/admin/config', self.admin)
        app.router.add_post('/am/admin/bridge', self.bridge)
        app.router.add_get('/am/access/{name}', self.asset)
        app.router.add_post('/api/am/access/heartbeat', self.heartbeat)
        app.router.add_get('/api/am/access', self.session)
        app.router.add_post('/api/am/access', self.action)
