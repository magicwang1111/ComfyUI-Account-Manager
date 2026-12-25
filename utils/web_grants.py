"""One-use editor grants for authenticated uploads and queue submissions."""
import asyncio
from contextvars import ContextVar
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from collections import OrderedDict

from aiohttp import web


# Set only by the authenticated ingress. Never derive this from workflow metadata.
submission_source = ContextVar('submission_source', default=None)


async def attributed(request, handler, channel):
    request['am_source'] = channel
    token = submission_source.set(channel)
    try:
        return await handler(request)
    finally:
        submission_source.reset(token)


UPLOADS = {'/upload/image', '/upload/video', '/upload/mask', '/easyuse/upload/csv', '/assets'}
TARGETS = UPLOADS | {'/prompt'}
METHODS = {'POST', 'PUT'}
TRUSTED = {'task_session', 'agent_session', 'signed_internal'}
TTL = 45
CAPACITY = 4096


def denial():
    return web.json_response({'error': 'web_authorization_required', 'success': False,
                              'message': '该操作需要网页编辑器授权，直连上传请提供有效的 Bearer 凭证。',
                              'retryable': False, 'retry_after': 0, 'request_id': secrets.token_hex(16)}, status=403,
                             headers={'Cache-Control': 'no-store'})


def session(request):
    token = request.cookies.get('jwt_token')
    bearer = request.headers.get('Authorization', '')
    if not token or (bearer.startswith('Bearer ') and bearer[7:] != token):
        return None
    if not request.get('user_id') or request.get('am_trusted_service'):
        return None
    return request['user_id'], request.host, hashlib.sha256(token.encode()).digest()


def browser_session(request):
    origin = request.headers.get('Origin')
    if origin not in (f'http://{request.host}', f'https://{request.host}'):
        return None
    identity = session(request)
    return (identity, origin) if identity else None


def limited(error, seconds):
    return web.json_response({'error': error, 'retry_after': seconds}, status=429,
                             headers={'Retry-After': str(seconds), 'Cache-Control': 'no-store'})


async def api_upload(request, handler, store):
    try:
        lock, delay, limits = await asyncio.to_thread(store.reserve_api_upload, request['user_id'])
    except (sqlite3.Error, OSError):
        raise web.HTTPServiceUnavailable(reason='Upload limit unavailable')
    if delay:
        return limited('upload_rate_limited', delay)
    if lock is None:
        return limited('upload_in_progress', 5)
    try:
        request['am_media_limits'] = limits
        return await handler(request)
    finally:
        lock.release()


def install_web_grants(app, server, port, is_admin, clock=time.monotonic, *, upload_store=None, direct=None, distributed=None, editor_secret=None):
    # Each worker owns its sockets and tickets. No database writes or shared secrets.
    pending = OrderedDict()
    # Keep the signed page binding valid through restarts. Upload tickets and
    # WebSocket bindings stay local, short lived and single use.
    key = (hmac.digest(editor_secret.encode(), f'am-editor-v1/{port}'.encode(), 'sha256')
           if editor_secret else secrets.token_bytes(32))
    cookie = f'am_editor_{port}'

    def page_value(identity):
        return hmac.digest(key, identity[2], 'sha256').hex()

    async def bind_socket(request, response):
        if request.path in ('/ws', '/api/ws') and isinstance(response, web.WebSocketResponse):
            response['am_editor_session'] = browser_session(request)
            response['am_connection'] = object()

    def editor(request):
        owner = browser_session(request)
        if owner and hmac.compare_digest(request.cookies.get(cookie, '').encode(), page_value(owner[0]).encode()):
            return owner
        return None

    async def media_limits(request):
        if not request.get('user_id'):
            raise web.HTTPUnauthorized()
        return web.json_response(await asyncio.to_thread(upload_store.media_limits),
                                 headers={'Cache-Control': 'no-store'})

    async def authorize(request):
        user = request.get('user_id')
        admin = user and await asyncio.to_thread(is_admin, user)
        # Existing admin tabs may predate the page binding. Renew it only after
        # the authenticated same-origin session matches the live editor socket.
        owner = browser_session(request) if admin else editor(request)
        method = request.headers.get('X-AM-Method')
        path = request.headers.get('X-AM-Path')
        sid = request.headers.get('X-AM-Client')
        ws = server.sockets.get(sid)
        if (not owner or method not in METHODS or path not in TARGETS or ws is None
                or ws.closed or ws.get('am_editor_session') != owner):
            if admin:
                return web.Response(status=204, headers={'Cache-Control': 'no-store'})
            return denial()
        now = clock()
        while pending and next(iter(pending.values()))[0] <= now:
            pending.popitem(last=False)
        if len(pending) >= CAPACITY:
            if admin:
                return web.Response(status=204, headers={'Cache-Control':'no-store'})
            return web.Response(status=429, headers={'Retry-After': str(TTL)})
        ticket = secrets.token_urlsafe(32)
        pending[ticket] = (now + TTL, owner, method, path, sid, ws['am_connection'])
        response = web.json_response({'ticket': ticket}, headers={'Cache-Control': 'no-store'})
        if admin and not editor(request):
            response.set_cookie(cookie, page_value(owner[0]), httponly=True, samesite='Strict', secure=request.secure)
        return response

    @web.middleware
    async def reads(request, handler):
        if (request.method not in ('GET', 'HEAD') or not request.get('user_id')
                or request.get('am_trusted_service') in TRUSTED):
            return await handler(request)
        identity = session(request)
        bound = identity and hmac.compare_digest(request.cookies.get(cookie, '').encode(), page_value(identity).encode())
        if not bound:
            request['am_stale_editor'] = cookie in request.cookies
            request['am_binding'] = '网页标识失效或不匹配' if cookie in request.cookies else '缺少网页标识'
        return await direct.read(request, handler, bound, is_admin)

    if direct:
        if distributed:
            distributed.direct_reads = reads
        else:
            app.middlewares.append(reads)

    async def tracked(request, handler, path, channel):
        if direct and path in UPLOADS:
            direct.observe(request,channel,'upload')
        response = await attributed(request,handler,channel)
        if direct and path=='/prompt' and response.status==200 and isinstance(response,web.Response):
            try:
                pid=json.loads(response.body).get('prompt_id')
                if isinstance(pid,str) and pid:
                    direct.observe(request,channel,'prompt',pid if channel=='web' else None)
                    if channel=='web':
                        direct.gate.web_activity.add(direct.gate.clock(),request['user_id'],pid)
            except (ValueError,TypeError,AttributeError):
                pass  # Metrics must never change the outcome of an accepted job.
        return response

    @web.middleware
    async def guard(request, handler):
        path = request.path.removeprefix('/api')
        if request.method == 'GET' and path in ('/', '/index.html'):
            response = await handler(request)
            identity = session(request)
            if identity and response.status == 200 and not response.prepared:
                response.set_cookie(cookie, page_value(identity), httponly=True, samesite='Strict', secure=request.secure)
            return response
        if (direct and request.method == 'POST' and request.get('user_id')
                and request.get('am_trusted_service') not in TRUSTED
                and (path.startswith('/account_manager/delivery-retry/')
                     or (path.startswith('/llm/agent-tasks/') and path.endswith('/recover')))):
            identity = session(request)
            if not (identity and hmac.compare_digest(request.cookies.get(cookie, '').encode(), page_value(identity).encode())):
                request['am_stale_editor'] = cookie in request.cookies
                if not await asyncio.to_thread(is_admin, request['user_id']):
                    request['am_binding'] = '网页标识失效或不匹配' if cookie in request.cookies else '缺少网页标识'
                    return await direct.run(request, handler, 'task')
                direct.observe_unbound(request,'task')
            else:
                request['am_source']='web'
                direct.observe(request,'web','task')
        if request.method not in METHODS or path not in TARGETS:
            return await handler(request)
        if request.get('am_trusted_service') in TRUSTED:
            return await attributed(request,handler,'internal')
        # Consume atomically before awaiting any upload or queue processing.
        grant = pending.pop(request.headers.get('X-AM-Web-Grant'), None)
        verified = False
        if grant:
            expires, owner, method, target, sid, socket_id = grant
            ws = server.sockets.get(sid)
            verified = (expires > clock() and method == request.method and target == path and owner == editor(request)
                        and ws is not None and ws.get('am_connection') is socket_id and not ws.closed)
        user = request.get('user_id')
        # Privilege affects admission only. Do not apply ordinary upload quotas
        # to an administrator who supplied a valid editor ticket.
        if user and (not verified or path in UPLOADS) and await asyncio.to_thread(is_admin, user):
            explicit = request.headers.get('Authorization','').startswith('Bearer ')
            channel = 'web' if verified or editor(request) else ('api' if explicit and cookie not in request.cookies else 'unknown')
            return await tracked(request,handler,path,channel)
        if verified:
            if upload_store and path in UPLOADS and path != '/upload/mask':
                request['am_media_limits'] = await asyncio.to_thread(upload_store.media_limits)
            request['am_source']='web'
            if direct and path in UPLOADS:
                return await direct.web_upload(request, handler)
            return await tracked(request,handler,path,'web')
        if (upload_store is not None and user and path in UPLOADS
                and 'X-AM-Web-Grant' not in request.headers
                and request.headers.get('Authorization', '').startswith('Bearer ')):
            if direct:
                request['am_stale_editor'] = cookie in request.cookies
                return await direct.run(request, handler)
            return await api_upload(request, handler, upload_store)
        return denial()

    if upload_store:
        app.router.add_get('/am/uploads/limits', media_limits)
    app.on_response_prepare.append(bind_socket)
    app.router.add_post('/am/uploads/authorize', authorize)
    app.middlewares.append(guard)
