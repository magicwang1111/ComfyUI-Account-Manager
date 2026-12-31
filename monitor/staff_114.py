"""Employee certificate activation, MFA and optional private CPU editor."""
import asyncio
import hashlib
import ipaddress
import os
from pathlib import Path
import sqlite3
import ssl
from types import SimpleNamespace

from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken

from .enroll_114 import SOURCES, HOST
from .local_policy import account_store
from .security import Denied, Store, enrollment
from .security.http import failure
from .security.passkey_http import handle

ROOT = Path(__file__).resolve().parent.parent
COOKIE = '__Host-am_staff'


def pickup_cipher():
    # Only the staff gateway receives this independent systemd credential.
    # A configured gateway must never silently rotate it on restart.
    if os.getenv('AM114_PERSIST_PICKUP') == '1':
        key = Path(os.environ['CREDENTIALS_DIRECTORY']) / 'employee-pickup.key'
        return Fernet(key.read_bytes())
    return Fernet(Fernet.generate_key())


class Staff:
    def __init__(self, path):
        self.users_db = account_store()(path)
        self.store = Store(path)
        self.store.initialize()
        self.pickup = pickup_cipher()
        self.codec = Fernet(Fernet.generate_key())

    def create_access_token(self, data, expire_minutes):
        return self.codec.encrypt(data['sid'].encode()).decode()

    def context(self, ip, fingerprint, origin):
        ctx = dict(peer=ip, ip=ip, secure=True, trusted=False, port=443, origin=origin,
                   device_prefix='__Host-staff-', device_review_only=True)
        with self.store.db() as db:
            self.store.check_ip(db, ctx, self.store.policy(db))
            enrollment.resolve(db, SimpleNamespace(devices={}, device_registration=True), ctx, fingerprint)
        return ctx

    def validate(self, ctx, cookies):
        try:
            sid = self.codec.decrypt(cookies.get(COOKIE, '').encode(), ttl=3600).decode()
        except InvalidToken:
            raise Denied('login_required', 401) from None
        with self.store.db() as db:
            row = enrollment.issued(db, ctx['certificate'])
        from .editor_identity import editor_record
        uid, record = editor_record(self.store, self.users_db, row['uid'])
        if not uid or record.get('admin') or not record.get('passkey_only'):
            raise Denied('account_changed')
        policy = self.store.validate(ctx, uid, False, cookies, sid, record=record)
        ctx['staff_name'] = record['username']
        return sid, uid, policy


def editor_headers(response, path, business):
    scripts = "script-src 'self'"
    cache = 'no-store'
    if business:
        from .canvas_extensions import WORKERS, MEDIA_PREFIX
        if path == '/' or path in WORKERS:
            scripts += " 'wasm-unsafe-eval'"
        # Only fixed, public binaries. Never cache employee media or account responses.
        if path.startswith(MEDIA_PREFIX) and path.endswith(('.wasm', '.tflite')):
            cache = 'private, max-age=86400, must-revalidate'
    response.headers.update({'Cache-Control': cache, 'X-Content-Type-Options': 'nosniff',
        'Content-Security-Policy': "default-src 'self'; " + scripts + "; img-src 'self' data: blob:; "
        "media-src 'self' blob:; worker-src 'self' blob:; connect-src 'self' wss://172.16.4.114 blob:; "
        "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
    return response


def application(auth, host=HOST, sources=SOURCES, canvas=False, slots=(1,), tracking=None, uploads=None):
    business = canvas in ('business', 'shared')
    if not slots or len(set(slots)) != len(slots) or any(type(i) is not int or not 1 <= i <= 8 for i in slots):
        raise ValueError('Expected employee pool slots 1 to 8')
    limit = (4<<20)+16384
    if business:
        from .canvas_media import MAX_REQUEST
        limit = MAX_REQUEST
    networks = tuple(map(ipaddress.ip_network, sources))
    origin = 'https://' + host
    from . import employee_http
    from .security.source import address
    from .pool_gateway import PoolTracker
    pool = canvas == 'shared' and isinstance(tracking, PoolTracker)
    if pool and (auth is None or tracking.auth is not auth):
        raise ValueError('Shared admission requires the gateway security store')

    @web.middleware
    async def guard(request, handler):
        program = employee_http.exclusive(request)
        try:
            ip = address(request.transport.get_extra_info('peername')[0])
        except (ValueError, TypeError, IndexError):
            return employee_http.error('source_denied',403)
        if program and (not pool or not any(ip in n for n in networks)):
            return employee_http.error('source_denied',403)
        if (not request.secure or request.host != host or (request.query_string and not canvas)
                or not any(ip in n for n in networks)):
            raise web.HTTPForbidden()
        if request.method not in ('GET', 'HEAD', 'POST') or 'Content-Encoding' in request.headers:
            raise web.HTTPForbidden()
        if not program and request.method == 'POST' and request.headers.getall('Origin', []) != [origin]:
            raise web.HTTPForbidden()
        cert = request.transport.get_extra_info('ssl_object').getpeercert(binary_form=True)
        if not cert and program:
            return employee_http.error("api_device_denied",403)
        if not cert:
            return web.Response(status=403, text='请先运行公司设备注册工具。获批安装后，请重启浏览器并选择本机的设备证书。')
        try:
            request['security'] = await asyncio.to_thread(auth.context, str(ip),
                                                          hashlib.sha256(cert).hexdigest(), origin)
            request['am_cookie'] = COOKIE
            if program:
                response = await employee_http.guarded(request,auth,tracking,uploads,slots)
            else:
                response = await handler(request)
        except Denied as exc:
            response = employee_http.error(exc.reason,exc.status) if program or request.path in ('/am/employee',*employee_http.WEB_PACKAGES) else failure(exc)
        except (OSError, sqlite3.Error):
            response = failure(Denied('storage_unavailable', 503))
        if response.prepared:
            return response
        return editor_headers(response, request.path, business)

    app = web.Application(middlewares=[guard], client_max_size=limit)
    if pool:
        app[employee_http.DEFINITIONS]=employee_http.Definitions()
    pages = {'/login': 'account-manager-web/passkey.html', '/am/security/login.js':'monitor/static/login.js',
             '/account-manager/css/styles.css':'account-manager-web/css/styles.css',
             '/account-manager/assets/1.png':'account-manager-web/assets/1.png'}

    async def page(request):
        return web.FileResponse(ROOT / pages[request.path])

    async def login(request):
        return await handle(request, auth.store, auth, 60)

    async def home(request):
        try:
            sid, uid, policy = await asyncio.to_thread(auth.validate, request['security'], request.cookies)
        except Denied as exc:
            if exc.status == 401:
                raise web.HTTPFound('/login')
            raise
        if pool and request.method == 'GET' and request.path == '/am/maintenance':
            return web.json_response({'paused': policy['maintenance_pause']})
        if pool and request.path in employee_http.WEB_PACKAGES:
            return await employee_http.web_download(request,auth,sid,uid)
        if pool and request.path == '/am/employee':
            try:
                return await employee_http.portal(request,auth,sid,uid,getattr(tracking,'limits',None))
            except (TypeError,ValueError,RecursionError):
                return employee_http.error('invalid_request',400)
        if pool and request.method=='GET' and request.path=='/api/extensions':
            from .canvas_extensions import extension_paths
            return web.json_response([*extension_paths(), '/extensions/am114/employee.js'])
        if pool and request.method=='GET' and request.path=='/extensions/am114/employee.js':
            return web.FileResponse(ROOT/'monitor/static/business/employee.js')
        if request.path == '/logout' and request.method == 'POST':
            await asyncio.to_thread(auth.store.revoke, sid)
            response = web.HTTPFound('/login')
            response.del_cookie(COOKIE, path='/', secure=True)
            return response
        if canvas:
            from .canvas_114 import assign, dispatch
            workspace = None
            if canvas == 'shared':
                from .canvas_accounts import account
                slot, workspace = await asyncio.to_thread(account, uid, slots=slots)
            else:
                slot = await asyncio.to_thread(assign, uid, slots=slots)
            if slot:
                async def send():
                    return await dispatch(request, f'/run/am114-canvas-{slot}/editor.sock', policy,
                                          lambda: auth.validate(request['security'], request.cookies), business=business, workspace=workspace)
                if uploads and request.method == 'POST':
                    from .canvas_media import UPLOADS
                    if request.path in UPLOADS:
                        async def watched():
                            return await uploads.observe(request, uid, request['security']['staff_name'], slot, send)
                        limits = getattr(tracking,'limits',None)
                        result = await limits.web_upload(uid,watched) if limits else await watched()
                        if pool and result.status==200:
                            app[employee_http.DEFINITIONS].invalidate(f'/run/am114-canvas-{slot}/editor.sock',workspace)
                        return result
                if tracking and request.method == 'POST' and request.path == '/api/prompt':
                    try:
                        if pool:
                            if policy['maintenance_pause']:
                                raise Denied('maintenance_paused', 423)
                            # Read the bounded body before the final policy check so a slow
                            # client cannot reserve a Web order before maintenance starts.
                            if (request.content_type != 'application/json' or not request.content_length
                                    or request.content_length > 4 << 20):
                                raise web.HTTPBadRequest()
                            await request.read()
                        return await tracking.submit(request,uid,slot,send)
                    except Denied as exc:
                        if exc.reason != 'maintenance_paused':
                            raise
                        return web.json_response({'error': {'type': exc.reason, 'details': '',
                            'message': employee_http.MESSAGES[exc.reason]}, 'node_errors': {}}, status=423)
                return await send()
            if request.path != '/':
                raise web.HTTPForbidden()
        return web.FileResponse(ROOT / 'monitor/static/staff.html')

    for path in pages:
        app.router.add_get(path, page)
    app.router.add_get('/am/passkey', login, allow_head=False)
    app.router.add_post('/am/passkey', login)
    app.router.add_get('/', home)
    app.router.add_post('/logout', home)
    if canvas:
        if uploads:
            app.cleanup_ctx.append(uploads.lifecycle)
        if tracking:
            app.cleanup_ctx.append(tracking.run)
        app.router.add_route('*', '/{tail:.*}', home)
    return app


if __name__ == '__main__':
    directory = Path(os.environ['CREDENTIALS_DIRECTORY'])
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(directory/'server.crt', directory/'server.key')
    tls.load_verify_locations(cafile=directory/'client-ca.crt')
    # A certificate-less browser receives only a static 403 with installation instructions.
    tls.verify_mode = ssl.CERT_OPTIONAL
    auth = Staff(Path('/var/lib/am114-monitor/users_db.json'))
    mode = os.environ.get('AM_CANVAS')
    slots = tuple(range(1, 9)) if mode in ('business','shared') else (1,)
    tracking = uploads = None
    if os.getenv('AM114_POOL') == '1':
        if mode != 'shared':
            raise RuntimeError('Shared employee workspaces required')
        from .gateway_uploads import GatewayUploads
        uploads = GatewayUploads(Path('/var/lib/am114-monitor/gateway-uploads'))
        from .pool_gateway import PoolTracker
        from .employee_limits import Limits
        tracking = PoolTracker(Path('/var/lib/am114-monitor/monitor.sqlite3'), auth)
        tracking.limits = Limits()
    elif mode in ('pilot','business','shared'):
        from .canvas_tracking import Tracker
        tracking = Tracker(Path('/var/lib/am114-monitor/monitor.sqlite3'))
    web.run_app(application(auth, canvas=mode if mode in ('pilot', 'business', 'shared') else False, slots=slots, tracking=tracking, uploads=uploads),
                host=HOST, port=443, ssl_context=tls, access_log=None)
