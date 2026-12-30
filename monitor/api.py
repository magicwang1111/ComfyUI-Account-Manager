"""Same-origin administrator HTTP API and isolated background workers."""
import os
import secrets
import asyncio
import csv
import functools
import io
import json
import logging
import math
import sqlite3
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web

from .security import Store as SecurityStore, Denied
from .security.admin import center
from .security.identity import digest
from .security.http import attach, intermediate, failure
from .auth import Auth, AuthError, COOKIE, read_accounts
from .connection_storage import MonitorStorage
from .reports import account_display
from .admin_bridge import AdminBridge
from . import local_policy
from .upload_storage import merge_archive, read_uploads, report as upload_report

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).parent / 'static'
STATE = web.AppKey('monitor_state', object)
ADMIN = getattr(web, 'RequestKey', web.AppKey)('monitor_admin', dict)


def csv_value(value):
    if value is None:
        return ''
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    text = str(value)
    # Excel may ignore arbitrary leading whitespace/control characters.
    index = 0
    while index < len(text) and (text[index].isspace() or unicodedata.category(text[index]) in ('Cc', 'Cf')):
        index += 1
    trimmed = text[index:]
    if trimmed.startswith(('=', '+', '-', '@')) or any(ord(c) < 32 for c in text):
        text = "'" + text
    return text


class Runtime:
    def __init__(self, config, background=True):
        from .source import Source
        from .store import Store, SyncEngine
        from .reports import Reports
        from .collector import Collector
        from .sampling import ResourceHistory
        self.config = config
        self.policy_socket = os.getenv('AM_POLICY_SOCKET')
        self.gateway = None
        if self.policy_socket and os.getenv('AM114_POOL') == '1':
            self.gateway = config.database.parent/'gateway-uploads'
            self.settings_lock = asyncio.Lock()
            self.upload_settings = None
        self.administration = AdminBridge(config.admin_bridge_key or config.scheduler.parent/'admin_bridge.key',
                                         [p for p in config.ports if p>=8184]+[p for p in config.ports if p<8184])
        self.security = SecurityStore(config.users)
        self.auth = Auth(config.users, config.session_hours)
        self.source = Source(config.scheduler, config.history)
        self.store = Store(config.database)
        self.reports = Reports(self.store)
        self.collector = Collector(self.source, config)
        self.history = ResourceHistory(config.database, interval=config.interval,
                                       minute_days=config.minute_days, hour_days=config.hour_days)
        self.syncer = SyncEngine(self.source, self.store, batch_size=config.batch_size, tick_seconds=config.interval)
        with closing(self.store.connect()) as database:
            self.source_identity = self.store.read_state(database).get('identity')
        self.source_changed = False
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='monitor-http')
        self.sync_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='monitor-sync')
        self.sample_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='monitor-sample')
        self.slots = asyncio.Semaphore(8)
        self.login_slots = asyncio.Semaphore(2)
        self.snapshot = None
        self.sync_error = None
        self.sample_error = None
        self.background = background
        self.tasks = []
        self.stopping = asyncio.Event()
        self.last_cleanup = 0

    async def work(self, fn, *args):
        try:
            await asyncio.wait_for(self.slots.acquire(), timeout=2)
        except asyncio.TimeoutError:
            raise web.HTTPServiceUnavailable(reason='query_capacity')
        try:
            return await asyncio.get_running_loop().run_in_executor(self.pool, functools.partial(fn, *args))
        finally:
            self.slots.release()

    def sample_once(self):
        try:
            identity = self.source.identity()
            if self.source_identity is None:
                self.source_identity = identity
            elif identity != self.source_identity:
                self.source_changed = True
        except OSError:
            pass  # Collector reports missing files as unavailable, never empty.
        self.source_changed = self.source_changed or self.sync_error == 'source_changed'
        snapshot = self.collector.sample()
        if self.source_changed:
            # A new source must not contribute jobs/owner occupancy to the old
            # index while the synchronizer waits for operator reconciliation.
            snapshot.update(counts=None, active_jobs=[], partial=True, error_code='source_changed',
                            last_success_at=(self.snapshot or {}).get('last_success_at'))
            snapshot['host'].pop('io_processes', None)
            for instance in snapshot['instances']:
                instance.update(connection='unknown', work_state='unknown', draining=None,
                                pid=None, cpu_percent=None, rss_bytes=None, heartbeat_age=None,
                                prompt_id=None, owner_id=None, observed_seconds=None, identity_verified=False,
                                anomaly='调度来源已变化，任务与实例归属暂停')
            snapshot['instance_counts'] = dict(online=0, idle=0, busy=0, offline=0,
                                               unknown=len(snapshot['instances']), draining=0)
            snapshot['alerts'] = [{'code': 'source_changed', 'severity': 'error',
                                  'message': '调度来源已变化，请确认来源并使用新监控库重新建立索引'}]
        # observe flushes at minute boundaries. Reports and shutdown flush on demand.
        self.history.observe(snapshot)
        if time.time() - self.last_cleanup >= 3600:
            self.history.cleanup(time.time())
            self.last_cleanup = time.time()
        return snapshot

    async def loop(self, sample=False):
        while not self.stopping.is_set():
            started = time.monotonic()
            delay = self.config.interval
            try:
                if sample:
                    self.snapshot = await asyncio.get_running_loop().run_in_executor(self.sample_pool, self.sample_once)
                    self.sample_error = None
                else:
                    result = await asyncio.get_running_loop().run_in_executor(self.sync_pool, self.sync_once)
                    self.sync_error = None if result.get('ok') else result.get('error_code', 'source_sync_unavailable')
                    if not self.sync_error and not result.get('backfill_complete', True):
                        delay = 0.1
            except Exception as exc:
                # Never include source error text/paths/logs in HTTP or logs.
                code = 'resource_storage_unavailable' if sample else 'source_sync_unavailable'
                if sample:
                    self.sample_error = code
                else:
                    self.sync_error = code
                LOG.warning('%s (%s)', code, type(exc).__name__)
            try:
                await asyncio.wait_for(self.stopping.wait(), max(0.05, delay - (time.monotonic() - started)))
            except asyncio.TimeoutError:
                pass

    def sync_once(self):
        try:
            self.source.keep_open()
        except (OSError, sqlite3.Error):
            pass  # Normal sync reports availability and retries the next tick.
        try:
            self.source.keep_history_open()
        except (OSError, sqlite3.DatabaseError):
            pass  # Optional history may be absent or between WAL sidecar lifetimes.
        return self.syncer.tick()

    async def start(self, app):
        await self.work(self.security.reset_monitor_sessions, self.config.port)
        if self.background:
            from .security.traffic import audit_loop
            self.audit_task=asyncio.create_task(audit_loop(self.security))
            await asyncio.get_running_loop().run_in_executor(self.sync_pool, self.store.keep_open)
            self.tasks = [asyncio.create_task(self.loop(True)), asyncio.create_task(self.loop(False))]
            if self.gateway:
                from .pool_panel import relay
                self.tasks.append(asyncio.create_task(relay(self)))

    async def close(self, app):
        if hasattr(self,'audit_task'):
            self.audit_task.cancel()
            await asyncio.gather(self.audit_task,return_exceptions=True)
        self.stopping.set()
        if self.tasks:
            await asyncio.gather(*self.tasks)
        loop = asyncio.get_running_loop()
        try:
            await loop.run_in_executor(self.sync_pool, self.source.close)
            await loop.run_in_executor(self.sample_pool, self.history.flush)
        finally:
            await loop.run_in_executor(self.sync_pool, self.store.close)
            for pool in (self.sample_pool, self.sync_pool, self.pool):
                await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)

    async def metadata(self):
        sync = await self.work(self.store.sync_status)
        return {'generated_at': time.time(), 'last_success_at': {
                    'scheduler': sync.get('last_success_at'),
                    'resources': (self.snapshot or {}).get('last_success_at')},
                'partial': bool(self.source_changed or self.sync_error or self.sample_error or not sync.get('backfill_complete', True)),
                'sync': sync}


def session_cookie(request):
    if getattr(request.app[STATE], 'vault', None):
        return '__Host-am_security'
    from .ingress import current
    return '__Host-am_monitor' if current() else COOKIE


@web.middleware
async def security(request, handler):
    state = request.app[STATE]
    config = state.config
    try:
        if (request.path == '/am/ready' and request.method == 'GET' and config.host == '127.0.0.1'
                and request.remote == '127.0.0.1' and not config.tls_cert):
            return web.json_response({'ready': True})
        if request.host.lower() != urlsplit(config.origin).netloc.lower():
            raise AuthError(400, 'invalid_host')
        if request.method not in ('GET', 'HEAD'):
            if request.headers.get('Origin') != config.origin:
                raise AuthError(403, 'invalid_origin')
        request['security'] = await state.work(state.security.context,request)
        if session_cookie(request) == '__Host-am_monitor':
            request['security']['device_prefix'] = '__Host-monitor-'
        public = request.path in ('/login', '/static/login.css', '/static/login.js', '/api/login')
        if getattr(state, 'vault', None):
            request['security']['device_prefix'] = '__Host-tls-'
            public = public or request.path.startswith('/apply/')
        if not public:
            try:
                request[ADMIN] = await state.work(state.auth.validate, request.cookies.get(session_cookie(request)))
                await state.work(state.security.validate,request['security'],request[ADMIN]['id'],True,
                                 request.cookies,digest(request.cookies[session_cookie(request)]),False,
                                 (await state.work(read_accounts,config.users,True)).get(request[ADMIN]['id']))
            except AuthError as exc:
                if exc.status == 401 and request.path == '/':
                    raise web.HTTPFound('/login')
                raise
        response = await handler(request)
    except Denied as exc:
        response = failure(exc)
        if exc.status == 401 and request.path == '/' and request.method == 'GET':
            response = web.Response(status=302, headers={'Location': '/login'})
            response.del_cookie(session_cookie(request), path='/', secure=session_cookie(request).startswith('__Host-'))
    except AuthError as exc:
        response = web.json_response({'error': exc.code}, status=exc.status)
        if exc.status in (401, 403):
            response.del_cookie(session_cookie(request), path='/', secure=session_cookie(request).startswith('__Host-'))
    except (ValueError, TypeError, json.JSONDecodeError):
        response = web.json_response({'error': 'invalid_parameters'}, status=400)
    except (sqlite3.Error, OSError):
        response = web.json_response({'error': 'data_unavailable'}, status=503)
    except web.HTTPException as exc:
        response = web.Response(status=exc.status, headers=exc.headers, body=exc.body)
    except Exception as exc:
        LOG.error('request_failed (%s)', type(exc).__name__)
        response = web.json_response({'error': 'internal_error'}, status=500)
    embedded = request.path in ('/security', '/resources', '/accounts', '/administration', '/uploads') and request.query.get('embed') == '1'
    response.headers.update({
        'Cache-Control': 'no-store', 'Pragma': 'no-cache',
        'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer',
        'X-Frame-Options': 'SAMEORIGIN' if embedded else 'DENY',
        'Content-Security-Policy': "default-src 'none'; script-src 'self'; style-src 'self'; "
                                   "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
                                   "frame-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors "
                                   + ("'self'" if embedded else "'none'"),
    })
    return response


async def login(request):
    state = request.app[STATE]
    body = await request.json()
    if not isinstance(body, dict):
        raise ValueError('body')
    # Limit expensive bcrypt concurrency separately from report queries.
    try:
        await asyncio.wait_for(state.login_slots.acquire(), 0.2)
    except asyncio.TimeoutError:
        raise AuthError(429, 'login_busy')
    try:
        ctx=request['security']
        username=body.get('username')
        challenge=body.get('challenge','')
        if not challenge:
            attempt=await state.work(state.security.attempt,ctx,username)
            try:
                uid,record=await state.work(state.auth.verify_password,username,body.get('password'),ctx['ip'])
            except AuthError:
                await state.work(state.security.outcome,attempt,'failure')
                raise
            await state.work(state.security.outcome,attempt,'verified')
        else:
            accounts=await state.work(read_accounts,state.config.users,True)
            matches=[(uid,r) for uid,r in accounts.items() if r['username']==username and r.get('admin')]
            if len(matches)!=1:raise AuthError(403,'invalid_challenge')
            uid,record=matches[0]
        token=secrets.token_urlsafe(48)
        result=await state.work(state.security.issue,ctx,uid,record,request.cookies,
                                request.headers.get('User-Agent',''),digest(token),state.auth.ttl,'monitor',challenge,body.get('code',''))
        if result.get('stage') == 'pending':
            from .security.http import pending_device
            return pending_device(result, ctx['secure'])
        if 'credential' not in result:return intermediate(result,username)
        user=state.auth.establish(uid,record,token)
    finally:
        state.login_slots.release()
    response = web.json_response({'user': user,'recovery':result.get('recovery')})
    response.set_cookie(session_cookie(request), token, max_age=int(state.auth.ttl), httponly=True,
                        secure=ctx["secure"] or state.config.secure_cookie, samesite='Strict', path='/')
    return attach(response,result,ctx["secure"] or state.config.secure_cookie)


async def logout(request):
    state = request.app[STATE]
    await state.work(state.security.revoke,digest(request.cookies[session_cookie(request)]))
    await state.work(state.auth.logout, request.cookies.get(session_cookie(request)))
    response = web.json_response({'ok': True})
    response.del_cookie(session_cookie(request), path='/', secure=session_cookie(request).startswith('__Host-'))
    return response


async def session(request):
    config = request.app[STATE].config
    return web.json_response({'user': request[ADMIN], 'demo': config.demo, 'timezone': config.timezone,
                              'refresh_seconds': config.interval})


async def accounts(state):
    return await state.work(read_accounts, state.config.users)


def params(request):
    # Duplicate parameter names are ambiguous; reject them.
    if len(request.query) != len(set(request.query)):
        raise ValueError('duplicate parameter')
    return dict(request.query)


async def overview(request):
    state = request.app[STATE]
    if state.snapshot is None:
        raise web.HTTPServiceUnavailable(reason='snapshot_not_ready')
    data = dict(state.snapshot)
    users = await accounts(state)
    recent = await state.work(state.reports.jobs, {'status': 'terminal', 'time_basis': 'finished', 'limit': '20'}, users)
    data['recent'] = recent['items']
    data['instances'] = [dict(i, username=account_display(i.get('owner_id'), users))
                         for i in data.get('instances', [])]
    data['active_jobs'] = [dict(j, username=account_display(j.get('owner_id'), users))
                           for j in data.get('active_jobs', [])]
    meta = await state.metadata()
    data['resource_last_success_at'] = data.get('last_success_at')
    data.update(meta)
    data['partial'] = bool(meta['partial'] or state.snapshot.get('partial'))
    data['alerts'] = list(data.get('alerts', []))
    for code in (state.sync_error, state.sample_error):
        if code:
            data['alerts'].append({'code': code, 'message': '数据采集异常，显示最后已知数据', 'severity': 'error'})
    dropped = getattr(state.history, 'dropped_intervals', 0)
    if dropped:
        data['alerts'].append({'code': 'resource_buffer_dropped', 'severity': 'warning',
                               'message': f'资源库曾持续写入失败，已丢弃 {dropped} 个缓冲区间；对应历史显示为空缺'})
    if time.time() - state.snapshot.get('at', 0) > state.config.interval * 2:
        data['partial'] = True
        data['alerts'].append({'code': 'stale', 'message': '实时数据已过期', 'severity': 'warning'})
    if not meta['sync'].get('backfill_complete', True):
        data['alerts'].append({'code': 'backfill', 'message': '历史数据尚未导入完成，统计仅覆盖已同步记录', 'severity': 'info'})
    data['demo'] = state.config.demo
    return web.json_response(data)


async def jobs(request):
    state = request.app[STATE]
    result = await state.work(state.reports.jobs, params(request), await accounts(state))
    result.update(await state.metadata())
    return web.json_response(result)


async def detail(request):
    state = request.app[STATE]
    users = await accounts(state)
    result = await state.work(state.reports.job, request.match_info['prompt_id'], users)
    if result is None:
        raise web.HTTPNotFound()
    if result['sequence'] < 0 and result['diagnostic_source'] == 'legacy':
        result.update(cloud_calls=[], cloud_calls_available=False, cancel_audit_unavailable=True,
                      attribution_note='历史归属仅供核对，未关联新账号。已隔离工作流、错误原文及云端请求。')
        result.update(await state.metadata())
        return web.json_response(result)
    try:
        result['provider_audit'] = await state.work(state.source.provider_audit, result['prompt_id'], result['owner_id'])
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        result['provider_audit'] = None
    try:
        result['cloud_calls'] = await state.work(state.source.cloud_calls, result['prompt_id'], result['owner_id'])
        result['cloud_calls_available'] = True
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        result['cloud_calls'] = []
        result['cloud_calls_available'] = False
    try:
        result.update(await state.work(state.source.cancellation_details, result['prompt_id'], result['owner_id']))
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        result['cancel_audit_unavailable'] = True
    for event in result.get('cancel_requests', []):
        event['username'] = users.get(event['actor_id'], {}).get('username')
    result['attribution_note'] = '归属账号和请求账号分别记录。取消请求不代表中断已生效，也不能证明云端已停止计费。'
    result.update(await state.metadata())
    return web.json_response(result)


async def users(request):
    state = request.app[STATE]
    query = params(request)
    query.setdefault('from', str(time.time() - 86400))
    query.setdefault('to', str(time.time()))
    start, end = float(query.get('from', time.time() - 86400)), float(query.get('to', time.time()))
    resources = await state.work(state.history.series, start, end, 'hour', state.config.timezone)
    occupancy = resources.get('owners', {}) if resources.get('owner_seconds') is not None else None
    result = await state.work(state.reports.users, query, await accounts(state), occupancy)
    result.update(await state.metadata())
    return web.json_response(result)


async def series(request):
    state = request.app[STATE]
    query = params(request)
    query.setdefault('from', str(time.time() - 86400))
    query.setdefault('to', str(time.time()))
    query.setdefault('timezone', state.config.timezone)
    result = await state.work(state.reports.series, query, await accounts(state))
    result['resources'] = await state.work(state.history.series, float(query['from']), float(query['to']),
                                          query.get('grain', 'hour'), query['timezone'], query.get('owner_id'))
    result.update(await state.metadata())
    return web.json_response(result)


async def export_csv(request):
    state = request.app[STATE]
    query = params(request)
    kind = query.pop('kind', 'jobs')
    query.pop('cursor', None)
    query.pop('page', None)
    query['limit'] = '200'
    if kind not in ('jobs', 'users'):
        raise ValueError('export kind')
    rows = []
    records = await accounts(state)
    occupancy = None
    if kind == 'users':
        query.setdefault('from', str(time.time() - 86400))
        query.setdefault('to', str(time.time()))
        start, end = float(query.get('from', time.time() - 86400)), float(query.get('to', time.time()))
        resources = await state.work(state.history.series, start, end, 'hour', state.config.timezone)
        occupancy = resources.get('owners', {}) if resources.get('owner_seconds') is not None else None
    while True:
        result = await state.work(state.reports.users, query, records, occupancy) if kind == 'users' else \
            await state.work(state.reports.jobs, query, records)
        if result['total'] > 10000:
            return web.json_response({'error': 'export_too_large', 'limit': 10000}, status=400)
        rows.extend(result['items'])
        await state.work(state.auth.validate, request.cookies.get(session_cookie(request)))
        if kind == 'jobs':
            if not result.get('next_cursor'):
                break
            query['cursor'] = result['next_cursor']
        else:
            if len(rows) >= result['total'] or not result['items']:
                break
            query['page'] = str(int(query.get('page', '1')) + 1)
        if len(rows) > 10000:
            raise ValueError('export too large')
    def encode():
        columns = (['prompt_id', 'username', 'owner_id', 'status', 'submitted_at', 'started_at',
                    'finished_at', 'ingress_port', 'worker_port', 'queue_seconds', 'total_seconds',
                    'wait_round', 'reason_code', 'summary', 'node_id', 'node_type', 'provider',
                    'error_code', 'suggestion', 'diagnostic_source', 'request_source', 'retry_source'] if kind == 'jobs' else
                   ['username', 'owner_id', 'deleted_user', 'submitted', 'completed', 'failed', 'cancelled',
                    'worker_lost', 'queued', 'running', 'waiting', 'success_rate', 'queue_avg',
                    'queue_p95', 'duration_avg', 'duration_p95', 'occupancy_seconds', 'last_job', 'last_abnormal'])
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow(['generated_at_utc', time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())])
        writer.writerow(columns)
        for row in rows:
            if kind == 'users':
                row = dict(row)
                for key in ('last_job', 'last_abnormal'):
                    if isinstance(row.get(key), dict):
                        row[key] = {name: value for name, value in row[key].items() if name not in (
                            'error_preview', 'message_note', 'message_state', 'exception_type',
                            'diagnostic_attempts', 'diagnostic_checked_at')}
            writer.writerow([csv_value(row.get(key)) for key in columns])
        return output.getvalue().encode('utf-8-sig')
    body = await state.work(encode)
    await state.work(state.auth.validate, request.cookies.get(session_cookie(request)))
    return web.Response(body=body, content_type='text/csv', charset='utf-8',
                        headers={'Content-Disposition': f'attachment; filename="monitor-{kind}.csv"'})


async def page(request):
    filename = 'login.html' if request.path == '/login' else 'index.html'
    return web.FileResponse(STATIC / filename)


async def static(request):
    name = request.match_info['name']
    if name == 'security.html':
        raise web.HTTPFound('/#security')
    if name not in ('security.css','security.js','login.css', 'login.js', 'app.css', 'app.js', 'workbench.css', 'embedded.css', 'embedded.js'):
        raise web.HTTPNotFound()
    return web.FileResponse(STATIC / name)


async def security_page(request):
    filename = 'security.html' if request.query.get('embed') == '1' else 'index.html'
    return web.FileResponse(STATIC / filename)


async def connection_page(request):
    if request.query.get('embed') != '1':
        return web.FileResponse(STATIC / 'index.html')
    html = (STATIC / 'connections.html').read_text(encoding='utf-8')
    return web.Response(text=embedded_html(html), content_type='text/html')


def embedded_html(html):
    return html.replace('</head>', '<link rel="stylesheet" href="/static/embedded.css">'
                        '<script src="/static/embedded.js" defer></script></head>')


async def connection_ui(request):
    name = {'ui.js': 'connections.js', 'style.css': 'connections.css'}.get(request.match_info['name'])
    if not name: raise web.HTTPNotFound()
    return web.FileResponse(STATIC / name)


async def connections(request):
    state = request.app[STATE]
    store = MonitorStorage(state.config.connection_dir or state.config.scheduler.parent / 'resource-monitor', 0)
    if request.path.endswith('/history'):
        hours = int(request.query.get('hours', '1'))
        port = int(request.query['port']) if 'port' in request.query else None
        if hours not in (1, 24, 168) or port is not None and port not in range(8180, 8188): raise ValueError()
        if state.policy_socket:
            return web.json_response(await local_policy.call(state.policy_socket,'history',dict(hours=hours,port=port)))
        return web.json_response({'samples': await state.work(store.history, hours, port),
                                 'maintenance': await state.work(store.maintenance, hours, port)})
    if state.policy_socket:
        return web.json_response(await local_policy.call(state.policy_socket,'connections',{}))
    return web.json_response({'instances': await state.work(store.current)})


async def administration_page(request):
    if request.query.get('embed') != '1':
        return web.FileResponse(STATIC / 'index.html')
    source=STATIC.parent.parent/'account-manager-web'/'administration.html'
    html=source.read_text(encoding='utf-8').replace('</head>', '<link rel="stylesheet" href="/static/workbench.css"></head>')
    return web.Response(text=embedded_html(html),content_type='text/html')


async def administration_asset(request):
    name=request.match_info['name']
    if name not in ('administration.js','administration.css'): raise web.HTTPNotFound()
    return web.FileResponse(STATIC.parent.parent/'account-manager-web'/name)


async def administration(request):
    state=request.app[STATE]
    data=await request.json() if request.method=='POST' else {'action':'read'}
    if not isinstance(data,dict): raise ValueError('action')
    if state.policy_socket:
        return await local_policy.administer(state, request[ADMIN]['id'], request['security'], data)
    status,result=await state.work(state.administration.request,request[ADMIN]['id'],data)
    return web.json_response(result,status=status)


async def uploads(request):
    state=request.app[STATE];query=request.query
    end=float(query.get('to',time.time()));start=float(query.get('from',end-86400))
    offset=int(query.get('offset',0));port=int(query['port']) if query.get('port') else None
    if not math.isfinite(start+end) or start>end or end-start>90*86400 or not 0<=offset<=2000:
        raise ValueError('filter')
    root=state.config.upload_dir or state.config.scheduler.parent/'upload-monitor'
    if state.gateway:
        from .pool_panel import health
        rows,partial=await state.work(read_uploads,state.gateway,start,end,query.get('user_id'),port)
        heartbeat=await state.work(health,state.gateway)
        partial = partial or not heartbeat['online']
        try:
            old,cut=await local_policy.call(state.policy_socket,'uploads',dict(start=start,end=end,owner=query.get('user_id'),port=port))
            rows=sorted(rows+old,key=lambda r:r['started_at'],reverse=True)
            partial=partial or cut or len(rows)>2000
            rows=rows[:2000]
        except web.HTTPException:
            partial=True
    elif state.policy_socket:
        rows,partial=await local_policy.call(state.policy_socket,'uploads',dict(start=start,end=end,owner=query.get('user_id'),port=port))
    else:
        if not root.is_dir(): return web.json_response({'error':'upload_source_unavailable'},status=503)
        rows,partial=await state.work(read_uploads,root,start,end,query.get('user_id'),port)
    rows,partial=await state.work(merge_archive,state.config.database.parent/'legacy-uploads',
                                  rows,partial,start,end,query.get('user_id'),port)
    group=query.get('size_group')
    if group:
        groups={'small':(0,1e6),'medium':(1e6,1e7),'large':(1e7,1e8),'huge':(1e8,1e9),'giant':(1e9,float('inf'))}
        if group not in groups: raise ValueError('size_group')
        low,high=groups[group]
        rows=[r for r in rows if r.get('file_bytes') is not None and low<=r['file_bytes']<high]
    for row in rows:
        if query.get('include_ip')!='1': row.pop('source_ip',None)
    if query.get('upload_id'):
        row=next((r for r in rows if r['upload_id']==query['upload_id']),None)
        if row is None: raise web.HTTPNotFound()
        return web.json_response(row)
    result=await state.work(upload_report,rows,start,end)
    result.update(partial=partial,failures=None,dropped=None,generated_at=time.time())
    if state.gateway:
        heartbeat['unmeasured'] = sum(1 for r in rows if r.get('observation')=='gateway_body_interval'
                                      and r.get('success') and r.get('file_bytes') is None)
        result.update(gateway=heartbeat,failures=heartbeat['failures'],dropped=heartbeat['dropped'])
    for row in rows: row.pop('curve',None)
    result['history']=[r for r in rows if r['stage'] not in ('receiving','processing')][offset:offset+100]
    return web.json_response(result)


def create_app(config, background=True):
    config.validate()
    app = web.Application(middlewares=[security], client_max_size=4096)
    state = Runtime(config, background=background)
    app[STATE] = state
    app.on_startup.append(state.start)
    app.on_cleanup.append(state.close)
    app.add_routes([web.get('/', page), web.get('/login', page), web.get('/static/{name}', static),
                    web.get('/resources', connection_page), web.get('/am/monitor/{name}', connection_ui),
                    web.get('/api/connections', connections), web.get('/api/connections/history', connections),
                    web.get('/accounts', administration_page), web.get('/administration', administration_page), web.get('/uploads', administration_page),
                    web.get('/am/access/{name}', administration_asset),
                    web.get('/api/administration', administration), web.post('/api/administration', administration),
                    web.get('/api/uploads', uploads),
                    web.post('/api/login', login), web.post('/api/logout', logout),
                    web.get('/security', security_page),
                    web.get('/api/security',center),web.post('/api/security',center),
                    web.get('/api/session', session), web.get('/api/overview', overview),
                    web.get('/api/jobs', jobs), web.get('/api/jobs/{prompt_id}', detail),
                    web.get('/api/users', users), web.get('/api/series', series),
                    web.get('/api/export.csv', export_csv)])
    return app
