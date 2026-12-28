"""Diagnostic only: never closes, pauses, authenticates or schedules business work."""
import asyncio
import collections
import contextlib
import logging
import json
import os
from pathlib import Path
import re
import time
import uuid

from aiohttp import web

from ..monitor.connection_storage import MonitorStorage
from .resource_metrics import ResourceHistory, sample_process, VIDEO, AUDIO
from .http_connection_monitor import HTTPConnectionMonitor
from .http_peaks import HTTPPeaks, light_fd_count, correlate_http

LOG = logging.getLogger(__name__)
IDENTIFIER = re.compile(r'^[a-zA-Z0-9_-]{1,80}$')


def identifier(value):
    return value if isinstance(value, str) and IDENTIFIER.fullmatch(value) else None


class ConnectionMonitor:
    def __init__(self, server, port, root, is_admin, interval=60, max_records=4096):
        self.server, self.port, self.is_admin = server, port, is_admin
        self.interval, self.max_records = max(10, min(300, interval)), max_records
        self.storage = MonitorStorage(root, port, int(os.getenv('AM_MONITOR_RETENTION_DAYS', '7')),
                                      int(os.getenv('AM_MONITOR_LOG_BYTES', str(32 * 1024 * 1024))))
        self.active, self.responses, self.pages = {}, {}, {}
        self.events = collections.deque(maxlen=max(1, min(65536, int(os.getenv('AM_MONITOR_QUEUE_SIZE', '8192')))))
        self.dropped = self.failures = 0
        self.totals = collections.Counter()
        self.resource_history = ResourceHistory()
        self.conditions = {}
        self.task = None
        self.enabled = True
        self.started = time.time()
        self.page_history = collections.deque(maxlen=362)
        self.http = (HTTPConnectionMonitor(port, max_records, self.event)
                     if os.getenv('AM_HTTP_MONITOR_ENABLED', '1') == '1' else None)
        self.light_interval = max(1, min(5, float(os.getenv('AM_HTTP_SAMPLE_SECONDS', '2'))))
        self.peaks = HTTPPeaks()
        self.light_task = None
        self.last_resource = {}

    def event(self, kind, row=None, **extra):
        if len(self.events) == self.events.maxlen: self.dropped += 1
        self.events.append({'at': time.time(), 'event': kind, 'instance_port': self.port,
                            'pid': os.getpid(), **(row or {}), **extra})
        self.totals[kind] += 1

    def guarded(self, operation, *args):
        try:
            return operation(*args)
        except Exception:  # Telemetry must never fail a business request.
            self.failures += 1
            if self.failures in (1, 10, 100): LOG.warning('Connection monitor degraded (%s errors)', self.failures)

    def begin(self, request, kind):
        if len(self.active) >= self.max_records:
            self.dropped += 1
            return None
        peer = request.transport.get_extra_info('peername') if request.transport else None
        local = request.transport.get_extra_info('sockname') if request.transport else None
        sock = request.transport.get_extra_info('socket') if request.transport else None
        row = {'connection_id': uuid.uuid4().hex, 'instance_port': self.port, 'pid': os.getpid(),
               'authenticated_user_id': request.get('user_id'), 'authenticated_username': request.get('user'),
               'remote_ip': peer[0] if peer else None, 'remote_port': peer[1] if peer else None,
               'local_ip': local[0] if local else None, 'local_port': local[1] if local else None,
               'socket_fd': sock.fileno() if sock else None,
               'client_id': identifier(request.query.get('clientId')), 'browser_id': None, 'page_id': None,
               'connection_type': kind, 'normalized_route': '/ws' if kind == 'websocket' else '/media',
               'websocket_role': ('main' if request.path in ('/ws', '/api/ws') else 'other') if kind == 'websocket' else None,
               'request_started_at': time.time(), 'connected_at': None, 'disconnected_at': None,
               'last_activity_at': None, 'close_reason': None, 'duration': None,
               'phase': 'request_started', 'range': 'Range' in request.headers}
        self.active[row['connection_id']] = row
        if kind == 'websocket' and row['websocket_role'] != 'main': row['normalized_route'] = '/websocket/other'
        request['am_monitor_id'] = row['connection_id']
        self.event('request_started', row)
        return row

    def confirm_ws(self, key):
        row, response = self.active.get(key), self.responses.get(key)
        if row and response is not None and not row['client_id']:
            row['client_id'] = next((identifier(sid) for sid, ws in self.server.sockets.items() if ws is response), None)
        # aiohttp 3.x sets _writer only AFTER super().prepare successfully wrote the handshake.
        # Read-only compatibility adapter; no class/global method replacements.
        if row and response is not None and getattr(response, '_writer', None) is not None and row['connected_at'] is None:
            row['connected_at'] = time.time()
            row['phase'] = 'websocket_open'
            self.event('websocket_open', row)
            if row['client_id'] and sum(r['client_id'] == row['client_id'] and r['connected_at'] is not None
                                        for r in self.active.values()) > 1:
                self.event('duplicate_client_id', row)

    async def prepared(self, request, response):
        self.guarded(self.on_prepared, request, response)
        if self.http and self.enabled: self.guarded(self.http.prepared, request, response)

    def on_prepared(self, request, response):
        key = request.get('am_monitor_id')
        row = self.active.get(key)
        if not row: return
        row['authenticated_user_id'] = request.get('user_id')
        row['authenticated_username'] = request.get('user')
        row['http_status'] = response.status
        row['phase'] = 'response_headers_prepared'
        if isinstance(response, web.WebSocketResponse) and response.status == 101:
            self.responses[key] = response
            asyncio.get_running_loop().call_soon(self.guarded, self.confirm_ws, key)
        elif row['connection_type'] == 'websocket':
            self.event('websocket_handshake_rejected', row)
        else:
            row['response_prepared_at'] = time.time()
            self.event('media_response_prepared', row)

    def finish(self, key, task):
        row = self.active.get(key)
        if not row: return
        self.confirm_ws(key)
        response = self.responses.pop(key, None)
        self.active.pop(key, None)
        now = time.time()
        row['request_task_ended_at'] = now
        row['duration'] = now - (row['connected_at'] or row['request_started_at'])
        cancelled = task.cancelled()
        error = None if cancelled else task.exception()
        result = task.result() if not cancelled and error is None else None
        completed_response = (isinstance(result, tuple) and len(result) == 2
                              and isinstance(result[0], web.StreamResponse) and type(result[1]) is bool)
        if row['connection_type'] == 'websocket':
            row['disconnected_at'] = now
            row['close_reason'] = response.close_code if response is not None else None
            kind = ('websocket_failed' if row['connected_at'] is None else
                    'websocket_closed' if row['close_reason'] in (1000, 1001) else 'websocket_abnormal_close')
        else:
            # Completion of aiohttp's per-request task includes finish_response, but FileResponse
            # file-close executors and keepalive TCP can outlive it. Never label this TCP close.
            row['stream_ended_at'] = now if completed_response and not result[1] else None
            row['stream_end_evidence'] = 'aiohttp_request_task_write_eof' if completed_response else 'unknown'
            row['file_descriptor_closed_at'] = None
            kind = 'media_request_task_ended'
        row['interrupted'] = cancelled or error is not None or row.get('handler_error', False) or bool(completed_response and result[1])
        if row['interrupted'] and row['connection_type'] != 'websocket': self.totals['media_interrupted'] += 1
        self.event(kind, row)

    def middleware(self):
        @web.middleware
        async def monitor(request, handler):
            token = self.guarded(self.http.begin, request) if self.http and self.enabled else None
            if token:
                asyncio.current_task().add_done_callback(lambda task: self.guarded(self.http.finish, token, task))
            path = request.path.removeprefix('/api')
            ext = Path(request.query.get('filename', '')).suffix.lower()
            kind = ('websocket' if request.headers.get('Upgrade', '').lower() == 'websocket' else
                    'video' if ext in VIDEO else 'audio' if ext in AUDIO else None)
            # All WS routes are observable; only known media routes are classified.
            if kind != 'websocket' and path not in ('/view', '/vhs/viewvideo'): kind = None
            row = self.guarded(self.begin, request, kind) if self.enabled and kind else None
            if row:
                key = row['connection_id']
                asyncio.current_task().add_done_callback(lambda task: self.guarded(self.finish, key, task))
            try:
                response = await handler(request)
                if row: row['handler_returned_at'] = time.time()
                return response
            except BaseException:
                if row: row['handler_error'] = True
                raise
            finally:
                if token: self.guarded(self.http.handler_ended, request)
        return monitor

    def identity_middleware(self):
        @web.middleware
        async def observe_identity(request, handler):
            if self.http and self.enabled: self.guarded(self.http.identity, request)
            return await handler(request)
        return observe_identity

    async def heartbeat(self, request):
        if not request.get('user_id'): raise web.HTTPUnauthorized()
        if not self.enabled: return web.json_response({'enabled': False})
        if request.content_length is not None and request.content_length > 8192: raise web.HTTPRequestEntityTooLarge(max_size=8192, actual_size=request.content_length)
        try:
            raw = await asyncio.wait_for(request.content.readexactly(8193), timeout=5)
        except asyncio.IncompleteReadError as error:
            raw = error.partial
        except asyncio.TimeoutError:
            raise web.HTTPRequestTimeout()
        if len(raw) > 8192: raise web.HTTPRequestEntityTooLarge(max_size=8192, actual_size=len(raw))
        try:
            data = json.loads(raw)
            if not isinstance(data, dict): raise ValueError()
            page = identifier(data.get('page_id'))
            if not page: raise ValueError()
            cleaned = {name: identifier(data.get(name)) for name in ('page_id', 'tab_id', 'browser_id', 'active_workflow_id')}
            for name in ('workflow_count', 'video_count', 'audio_count', 'media_loading', 'ws_open_count', 'ws_reconnect_count', 'ws_state',
                         'media_resource_entries', 'media_external_entries', 'media_zero_transfer_entries'):
                value = data.get(name)
                if value is not None and (type(value) is not int or not 0 <= value <= 100000): raise ValueError()
                cleaned[name] = value
            cleaned['hidden'] = data.get('hidden') is True
            for name in ('page_loaded_at', 'last_disconnected_at'):
                value = data.get(name)
                if value is not None and (type(value) not in (int, float) or not 0 <= value <= 4102444800): raise ValueError()
                cleaned[name] = value
        except (ValueError, TypeError): raise web.HTTPBadRequest(reason='Invalid diagnostic fields')
        owner = str(request['user_id'])
        key = (owner, page)
        now = time.time()
        old = self.pages.get(key)
        if old and not data.get('left') and not old.get('left') and now - old['last_heartbeat_at'] < min(10, self.interval / 2):
            return web.json_response({'enabled': True, 'interval': self.interval, 'throttled': True})
        if not old and (len(self.pages) >= self.max_records or sum(k[0] == owner for k in self.pages) >= 256):
            self.dropped += 1
            return web.json_response({'enabled': True, 'interval': self.interval, 'dropped': True})
        cleaned.update(authenticated_user_id=owner, authenticated_username=request['user'],
                       first_seen_at=old['first_seen_at'] if old else now, last_heartbeat_at=now,
                       client_id=identifier(data.get('client_id')), source='client_reported',
                       left=data.get('left') is True)
        self.pages[key] = cleaned
        # Report-only linkage is deliberately NOT treated as verified identity of a WS.
        matches = [r for r in self.active.values() if str(r['authenticated_user_id']) == owner
                   and r['client_id'] and r['client_id'] == cleaned['client_id']]
        pages = [p for p in self.pages.values() if p['authenticated_user_id'] == owner
                 and p['client_id'] == cleaned['client_id'] and not p['left']
                 and now - p['last_heartbeat_at'] <= self.interval * 3]
        for row in matches:
            if len(pages) == 1:
                row['page_id'] = pages[0]['page_id']
                row['browser_id'] = pages[0]['browser_id']
                row['page_link'] = 'client_reported'
            elif len(pages) > 1:
                row['page_id'] = row['browser_id'] = None
                row['page_link'] = 'ambiguous'
            elif row['page_id']:
                row['page_link'] = 'client_reported_departed'
        return web.json_response({'enabled': True, 'interval': self.interval})

    def state(self):
        now = time.time()
        self.pages = {k: p for k, p in self.pages.items() if now - p['last_heartbeat_at'] < 3600}
        for key in tuple(self.responses): self.guarded(self.confirm_ws, key)
        pages = [dict(p, stale=p['left'] or now - p['last_heartbeat_at'] > self.interval * 3) for p in self.pages.values()]
        fresh = [p for p in pages if not p['stale']]
        active = [dict(r, duration=now - (r['connected_at'] or r['request_started_at'])) for r in self.active.values()]
        # The Account Manager replaces get_current_queue_volatile with an
        # account-filtered distributed query. Read local counts without that
        # identity context, database I/O, payload copies or blocking the loop.
        queue = self.server.prompt_queue
        running = queued = None
        try:
            acquired = queue.mutex.acquire(blocking=False)
            if acquired:
                try:
                    running, queued = len(queue.currently_running), len(queue.queue)
                finally:
                    queue.mutex.release()
        except AttributeError:
            pass  # Unsupported queue adapter: unknown, never invent an idle state.
        counts = {'ws_tracked': sum(r['connected_at'] is not None for r in active if r['connection_type'] == 'websocket'),
                  'ws_main': sum(r['connected_at'] is not None for r in active if r['websocket_role'] == 'main'),
                  'ws_registered': len(self.server.sockets), 'pages_reported': len(fresh),
                  'users_reported': len({p['authenticated_user_id'] for p in fresh} |
                                        {str(r['authenticated_user_id']) for r in active if r['connected_at'] and r['authenticated_user_id']}),
                  'workflows_reported': (sum(p['workflow_count'] for p in fresh)
                                         if all(p['workflow_count'] is not None for p in fresh) else None),
                  'video_request_tasks': sum(r['connection_type'] == 'video' for r in active),
                  'audio_request_tasks': sum(r['connection_type'] == 'audio' for r in active),
                  'range_request_tasks': sum(r['range'] for r in active if r['connection_type'] != 'websocket'),
                  'media_streams_exact': None, 'running': running, 'queued': queued,
                  'dropped': self.dropped, 'monitor_errors': self.failures, **self.totals}
        http = self.guarded(self.http.snapshot) if self.http and self.enabled else None
        if http and self.failures: http['summary']['tracking_complete'] = False
        return {'at': now, 'instance_port': self.port, 'pid': os.getpid(), 'pages': pages,
                'connections': active, 'counts': counts, 'enabled': self.enabled,
                'sample_interval': self.interval, 'tracking_complete': self.dropped == 0 and self.failures == 0 and (not http or http['summary']['tracking_complete']),
                'queue_scope': 'local_process_memory', 'http':http,
                'http_summary':http['summary'] if http else None, 'peaks':self.peaks.snapshot() if self.http else None}

    def alerts(self, snapshot):
        resource = snapshot.get('resource', {})
        counts = snapshot['counts']
        conditions = {}
        ratio = resource.get('fd_ratio') or 0
        for level, threshold in [('warning', .70), ('critical', .85), ('urgent', .95)]:
            conditions['fd_' + level] = ratio >= float(os.getenv('AM_MONITOR_FD_' + level.upper(), threshold))
        conditions['ws_registry_difference'] = counts['ws_main'] - counts['ws_registered'] >= 2
        pages = collections.Counter(r['page_id'] for r in snapshot['connections'] if r['page_id'] and r['connected_at'] and r['websocket_role'] == 'main')
        conditions['duplicate_page_ws_reported'] = any(n > 1 for n in pages.values())
        clients = collections.Counter(r['client_id'] for r in snapshot['connections'] if r['client_id'] and r['connected_at'] and r['websocket_role'] == 'main')
        conditions['duplicate_client_id'] = any(n > 1 for n in clients.values())
        fresh_pages = {(p['authenticated_user_id'], p['page_id']) for p in snapshot['pages'] if not p['stale']}
        conditions['ws_without_fresh_page_reported'] = any(r['connected_at'] and r['page_id']
            and (str(r['authenticated_user_id']), r['page_id']) not in fresh_pages
            and snapshot['at'] - r['connected_at'] >= 300 for r in snapshot['connections'])
        now, alerts = snapshot['at'], []
        self.page_history.append((now, counts['pages_reported'], snapshot.get('lifecycle')))
        recent = [p for p in self.page_history if now - p[0] <= 3600 and p[2] == snapshot.get('lifecycle')]
        growth = resource.get('fd_growth', {}).get('3600')
        conditions['fd_growth_pages_stable'] = (growth is not None and growth >= int(os.getenv('AM_MONITOR_GROWTH_WARN', '100'))
            and bool(recent) and now - recent[0][0] >= 3500 and max(p[1] for p in recent) - min(p[1] for p in recent) <= 1)
        for key, present in conditions.items():
            if not present: self.conditions.pop(key, None)
            else:
                since = self.conditions.setdefault(key, now)
                if now - since >= float(os.getenv('AM_MONITOR_ALERT_SECONDS', '180')):
                    alerts.append({'code': key, 'since': since, 'diagnostic_only': True})
        return alerts

    def persist(self, state, events):
        try:
            state['resource'] = self.resource_history.update(sample_process(os.getpid(), self.port))
            by_fd = {row['socket_fd']: row for row in state['connections'] if row.get('socket_fd') is not None}
            for tcp in state['resource']['tcp']:
                for fd in tcp['fds']:
                    row = by_fd.get(fd)
                    if row and all(row.get(key) == tcp.get(key) for key in ('local_ip', 'local_port', 'remote_ip', 'remote_port')):
                        tcp['connection_type'] = row['connection_type']
                        tcp['classification_evidence'] = 'active_request_fd_and_tuple'
                        break
            state['lifecycle'] = state['resource']['lifecycle']
            if state.get('http'): correlate_http(state['resource'], state['http'])
            state['resource_summary'] = {k: state['resource'].get(k) for k in
                ('fd_total', 'fd_soft', 'fd_ratio', 'fd_growth', 'tcp_directions', 'rss_bytes', 'cpu_percent')}
        except (OSError, ValueError, AttributeError):
            state['resource'] = {'status': 'unknown'}
            state['lifecycle'] = f'{os.getpid()}:{self.started}'
        state['alerts'] = self.alerts(state)
        self.storage.write(state, events)

    async def light_loop(self):
        while True:
            try:
                self.http.sweep()
                if getattr(self,'security',None):
                    policy=await asyncio.to_thread(self.security.current)
                    if policy['mode']!='observe':
                        self.http.reclaim(policy['idle_seconds'],policy['idle_hard'])
                fd = await asyncio.to_thread(light_fd_count)
                signals = self.peaks.observe(fd, self.http, self.last_resource.get('fd_soft'))
                await asyncio.to_thread(self.storage.light, self.http.lifecycle, self.peaks.snapshot())
                if signals:
                    state = self.state()
                    evidence = {'at':state['at'], 'instance_port':self.port, 'pid':os.getpid(),
                        'fd_total':fd, 'signals':signals, 'http':state['http'], 'counts':state['counts'],
                        'peaks':state['peaks'], 'diagnostic_only':True}
                    await asyncio.to_thread(self.diagnostic, evidence)
            except Exception:
                self.failures += 1
            await asyncio.sleep(self.light_interval)

    def diagnostic(self, evidence):
        try:
            evidence['resource'] = sample_process(os.getpid(), self.port)
            correlate_http(evidence['resource'], evidence['http'])
        except OSError:
            evidence['resource'] = {'status':'unavailable'}
        self.storage.diagnostic(evidence)

    async def loop(self):
        while True:
            events = list(self.events)
            self.events.clear()
            try:
                state = self.state()
                await asyncio.to_thread(self.persist, state, events)
                self.last_resource = state.get('resource', {})
            except Exception:
                self.failures += 1
                self.dropped += len(events)
                if self.failures in (1, 10, 100): LOG.warning('Resource monitor storage unavailable; business continues')
            await asyncio.sleep(self.interval)

    async def start(self, app):
        self.task = asyncio.create_task(self.loop(), name='account-resource-monitor')
        if self.http: self.light_task = asyncio.create_task(self.light_loop(), name='account-http-light-sampler')

    async def stop(self, app):
        self.enabled = False
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError): await self.task
        if self.light_task:
            self.light_task.cancel()
            with contextlib.suppress(asyncio.CancelledError): await self.light_task
        if self.http: self.http.clear()
        self.responses.clear()
        self.active.clear()
        self.pages.clear()

    async def query(self, request):
        if not request.get('user_id') or not self.is_admin(request['user_id']): raise web.HTTPForbidden()
        return web.json_response({'instances': await asyncio.to_thread(self.storage.current, self.interval * 3)},
                                 headers={'Cache-Control': 'no-store'})

    async def history(self, request):
        if not request.get('user_id') or not self.is_admin(request['user_id']): raise web.HTTPForbidden()
        try:
            hours = int(request.query.get('hours', '1'))
            port = int(request.query['port']) if 'port' in request.query else None
            if hours not in (1, 24, 168) or port is not None and port not in range(8180, 8188): raise ValueError()
        except ValueError: raise web.HTTPBadRequest()
        return web.json_response({'samples': await asyncio.to_thread(self.storage.history, hours, port),
                                 'maintenance': await asyncio.to_thread(self.storage.maintenance, hours, port)},
                                 headers={'Cache-Control': 'no-store'})

    async def page(self, request):
        if not request.get('user_id') or not self.is_admin(request['user_id']): raise web.HTTPForbidden()
        return web.FileResponse(Path(__file__).parents[1] / 'monitor/static/connections.html')

    async def ui(self, request):
        if not request.get('user_id') or not self.is_admin(request['user_id']): raise web.HTTPForbidden()
        name = {'ui.js': 'connections.js', 'style.css': 'connections.css'}.get(request.match_info['name'])
        if not name: raise web.HTTPNotFound()
        return web.FileResponse(Path(__file__).parents[1] / 'monitor/static' / name)


def install_monitor(app, server, port, root, is_admin):
    if os.getenv('AM_MONITOR_ENABLED', '0') != '1': return None
    monitor = ConnectionMonitor(server, int(port), Path(os.getenv('AM_MONITOR_DIR', str(root / 'resource-monitor'))),
                                is_admin, int(os.getenv('AM_MONITOR_INTERVAL', '60')),
                                max(128, min(16384, int(os.getenv('AM_MONITOR_MAX_RECORDS', '4096')))))
    app.middlewares.insert(0, monitor.middleware())
    if monitor.http: app.middlewares.append(monitor.identity_middleware())
    app.on_response_prepare.append(monitor.prepared)
    app.on_startup.append(monitor.start)
    app.on_cleanup.append(monitor.stop)
    app.router.add_post('/am/monitor/page', monitor.heartbeat)
    app.router.add_post('/api/am/monitor/page', monitor.heartbeat)
    app.router.add_get('/am/monitor/current', monitor.query)
    app.router.add_get('/am/monitor/history', monitor.history)
    app.router.add_get('/am/monitor', monitor.page)
    app.router.add_get('/am/monitor/{name}', monitor.ui)
    return monitor
