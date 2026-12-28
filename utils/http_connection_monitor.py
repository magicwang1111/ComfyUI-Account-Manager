"""Bounded transport diagnostics with explicit idle-only reclamation."""
import collections
import copy
import os
from pathlib import Path
import re
import time
import uuid
import weakref

import aiohttp
from aiohttp import web

from .resource_metrics import AUDIO, IMAGE, VIDEO

ID = re.compile(r'^[a-zA-Z0-9_-]{1,80}$')
IDLE_BUCKETS = ((10, '0-10s'), (30, '10-30s'), (60, '30-60s'), (300, '1-5m'),
                (900, '5-15m'), (1800, '15-30m'), (3600, '30-60m'), (3900, '60-65m'))
STATIC = {'javascript', 'css', 'font', 'static', 'assets', 'extensions', 'scripts'}


def idle_bucket(seconds):
    if seconds is None: return 'unknown'
    return next((name for limit, name in IDLE_BUCKETS if seconds < limit), '>65m')


def route_category(request):
    """Only fixed labels leave this function, never filenames or query strings."""
    path = request.path.lower()
    if request.headers.get('Upgrade', '').lower() == 'websocket': return 'websocket'
    if path.startswith(('/am/monitor', '/api/am/monitor')): return 'monitor_api'
    if path.startswith('/account-manager') or path in ('/login', '/logout', '/register', '/generate_token'):
        return 'account_api'
    clean = path.removeprefix('/api')
    if clean in ('/view', '/vhs/viewvideo'):
        ext = Path(request.query.get('filename', '')).suffix.lower()
        if ext in VIDEO: return 'video'
        if ext in AUDIO: return 'audio'
        if ext in IMAGE: return 'image'
        return 'api_view' if path.startswith('/api/') else 'view'
    if clean.startswith('/userdata/'): return 'userdata'
    for name in ('object_info', 'jobs', 'queue', 'history'):
        if clean == '/' + name or clean.startswith('/' + name + '/'): return name
    ext = Path(path).suffix
    if ext in ('.js', '.mjs'): return 'javascript'
    if ext == '.css': return 'css'
    if ext in ('.woff', '.woff2', '.ttf', '.otf', '.eot'): return 'font'
    if ext in IMAGE or ext in ('.ico', '.svg'): return 'image' if clean.startswith('/view') else 'static'
    if ext in VIDEO: return 'video'
    if ext in AUDIO: return 'audio'
    for prefix in ('assets', 'extensions', 'scripts'):
        if path.startswith('/' + prefix + '/'): return prefix
    return 'other_api' if path.startswith('/api/') else 'unclassified'


def new_stats():
    return {'requests': 0, 'connections': 0, 'completed': 0, 'interrupted': 0,
            'response_seconds_sum': 0., 'response_seconds_max': None, 'status_codes': {}, 'last_request_at': None}


def route_family(request):
    path = request.path
    for prefix in ('/assets/', '/extensions/', '/scripts/', '/api/userdata/'):
        if path.startswith(prefix): return prefix + '*'
    if path in ('/api/view', '/view', '/api/object_info', '/api/jobs', '/api/queue', '/api/history', '/ws', '/api/ws'):
        return path
    return 'other'


class HTTPConnectionMonitor:
    def __init__(self, port, max_records=4096, event=None):
        self.port, self.max_records, self.event = port, max_records, event
        try:
            ticks = Path('/proc/self/stat').read_text().rsplit(')', 1)[1].split()[19]
        except OSError:
            ticks = uuid.uuid4().hex
        self.lifecycle = f'{os.getpid()}:{ticks}'
        self.by_transport = weakref.WeakKeyDictionary()
        self.refs, self.rows, self.requests = {}, {}, {}
        self.routes, self.user_routes, self.families = {}, {}, {}
        self.totals = collections.Counter({'opened':0, 'closed':0, 'requests':0, 'range_requests':0, 'static_requests':0})
        self.closed_idle = collections.Counter()
        self.recent = collections.deque(maxlen=128)
        self.dropped = 0
        # Verified against the production version. Unknown task semantics must fail open.
        self.completion_adapter = aiohttp.__version__ == '3.13.5'

    def begin(self, request):
        transport = request.transport
        if transport is None: return None
        key = self.by_transport.get(transport)
        now = time.time()
        if key is None or key not in self.rows:
            if len(self.rows) >= self.max_records:
                self.dropped += 1
                return None
            key = uuid.uuid4().hex
            local, peer = transport.get_extra_info('sockname'), transport.get_extra_info('peername')
            sock = transport.get_extra_info('socket')
            self.by_transport[transport] = key
            self.refs[key] = weakref.ref(transport)
            self.rows[key] = {'instance_port':self.port, 'process_lifecycle_id':self.lifecycle,
                'connection_id':key, 'protocol':'http', 'local_address':local[0] if local else None,
                'local_port':local[1] if local else None, 'remote_address':peer[0] if peer else None,
                'remote_port':peer[1] if peer else None, 'socket_fd':sock.fileno() if sock else None,
                'first_observed_at':now, 'connected_at':None, 'first_request_at':now,
                'last_observed_alive_at':now,
                'last_request_at':now, 'last_response_completed_at':None, 'disconnected_at':None,
                'request_count':0, 'active_request_count':0, 'last_route_category':None,
                'route_category_counts':{}, 'authenticated_user_ids':[], 'authenticated_usernames':[],
                'route_family_counts':{},
                'identity_confidence':'unknown', 'identities_truncated':False, 'unauthenticated_requests':0,
                'browser_id':None, 'browser_ids':[], 'browser_identity_confidence':'client_declared', 'page_id':None,
                'http_version':None, 'request_keep_alive':None, 'response_keep_alive':None,
                'request_body_consumed':None,
                'connection_state':'processing_http', 'total_response_bytes':None,
                'aiohttp_reported_output_bytes':None,
                'response_bytes_evidence':'aiohttp_body_length_not_tcp_bytes',
                'idle_duration':None, 'observed_duration':0., 'close_reason':None,
                'effective_keepalive_timeout':getattr(request.protocol, 'keepalive_timeout', None),
                'completion_evidence':'unknown', 'range_requests':0}
            self.totals['opened'] += 1
        row = self.rows[key]
        if len(self.requests) >= self.max_records * 2:
            self.dropped += 1
            row['connection_state'] = 'unknown'
            return None
        token = uuid.uuid4().hex
        category = route_category(request)
        row['request_count'] += 1
        row['active_request_count'] += 1
        row['last_request_at'], row['last_route_category'] = now, category
        row['http_version'] = f'{request.version.major}.{request.version.minor}'
        row['request_keep_alive'] = request.keep_alive
        row['request_body_consumed'] = request.content.at_eof()
        row['connection_state'] = 'processing_media' if category in ('video', 'audio', 'image') else 'processing_http'
        row['range_requests'] += int('Range' in request.headers)
        counts = row['route_category_counts']
        stats = self.routes.setdefault(category, new_stats())
        stats['requests'] += 1
        stats['connections'] += int(category not in counts)
        stats['last_request_at'] = now
        counts[category] = counts.get(category, 0) + 1
        family = route_family(request)
        family_stats = self.families.setdefault(family, new_stats())
        family_stats['requests'] += 1
        family_stats['connections'] += int(family not in row['route_family_counts'])
        family_stats['last_request_at'] = now
        row['route_family_counts'][family] = row['route_family_counts'].get(family, 0) + 1
        browser = request.cookies.get('am_diag_browser', '')
        if ID.fullmatch(browser) and browser not in row['browser_ids'] and len(row['browser_ids']) < 16:
            row['browser_ids'].append(browser)
        self.requests[token] = {'connection_id':key, 'category':category, 'family':family, 'at':now, 'user':None,
                                'identity_observed':False, 'status':None}
        request['am_http_token'] = token
        timing = {'request_entered_at': now, 'response_completed_at': None, 'completion_evidence': 'pending'}
        self.requests[token]['timing'] = timing
        request['am_http_timing'] = timing
        self.totals['requests'] += 1
        self.totals['range_requests'] += int('Range' in request.headers)
        self.totals['static_requests'] += int(category in STATIC)
        return token

    def handler_ended(self, request):
        self.identity(request)
        item = self.requests.get(request.get('am_http_token'))
        if item:
            row = self.rows.get(item['connection_id'])
            if row: row['request_body_consumed'] = request.content.at_eof()

    def identity(self, request):
        item = self.requests.get(request.get('am_http_token'))
        if not item or item['identity_observed']: return
        # Already authenticated by existing middleware. Never trust headers or IP.
        uid, name = request.get('user_id'), request.get('user')
        if not isinstance(uid, (str, int)) or not isinstance(name, str): return
        uid, name = str(uid), name[:128]
        if len(uid) > 128: return
        item['identity_observed'], item['user'] = True, uid
        row = self.rows[item['connection_id']]
        if uid not in row['authenticated_user_ids']:
            if len(row['authenticated_user_ids']) < 16:
                row['authenticated_user_ids'].append(uid)
                row['authenticated_usernames'].append(name)
            else: row['identities_truncated'] = True
        row['identity_confidence'] = ('observed_multiple' if len(row['authenticated_user_ids']) > 1 or row['identities_truncated'] else 'observed_single')
        if uid not in self.user_routes and len(self.user_routes) >= 256:
            self.dropped += 1
            return
        user = self.user_routes.setdefault(uid, {'username':name, 'routes':{}})
        stats = user['routes'].setdefault(item['category'], new_stats())
        stats['requests'] += 1
        stats['last_request_at'] = item['at']
        # Per-user distinct route connections are counted from a bounded per-connection set.
        seen = row.setdefault('user_route_seen', {})
        route_seen = seen.setdefault(uid, []) if uid in row['authenticated_user_ids'] else None
        if route_seen is not None and item['category'] not in route_seen:
            route_seen.append(item['category']); stats['connections'] += 1

    def prepared(self, request, response):
        token = request.get('am_http_token')
        item = self.requests.get(token)
        if not item: return
        self.identity(request)
        row = self.rows[item['connection_id']]
        item['status'] = response.status
        row['response_keep_alive'] = response.keep_alive
        row['connection_state'] = 'sending_media' if item['category'] in ('video', 'audio', 'image') or 'Range' in request.headers else 'sending_http'
        if response.content_type.startswith(('video/', 'audio/', 'image/')): row['connection_state'] = 'sending_media'
        elif type(response) is web.StreamResponse: row['connection_state'] = 'sending_stream'
        if isinstance(response, web.WebSocketResponse) and response.status == 101:
            row['connection_state'] = 'upgrading'
            item['ws_ref'] = weakref.ref(response)

    def finish(self, token, task):
        item = self.requests.pop(token, None)
        if not item: return
        row = self.rows.get(item['connection_id'])
        if not row: return
        row['active_request_count'] -= 1
        if not item['identity_observed']: row['unauthenticated_requests'] += 1
        error = task.cancelled() or task.exception() is not None
        result = None if error else task.result()
        known = (self.completion_adapter and isinstance(result, tuple) and len(result) == 2
                 and isinstance(result[0], web.StreamResponse) and type(result[1]) is bool)
        now = time.time()
        complete = known and not result[1]
        if 'timing' in item:
            item['timing'].update(response_completed_at=now if complete else None,
                                 completion_evidence='aiohttp_3.13.5_request_task_write_eof' if complete else 'unknown')
        if complete:
            row['last_response_completed_at'] = now
            row['completion_evidence'] = 'aiohttp_3.13.5_request_task_write_eof'
            row['aiohttp_reported_output_bytes'] = (row['aiohttp_reported_output_bytes'] or 0) + result[0].body_length
            if not row['active_request_count']: row['connection_state'] = 'response_written'
        elif not row['active_request_count']:
            row['connection_state'] = 'unknown'
            row['completion_evidence'] = 'interrupted' if error or known else 'unsupported_request_task'
        status = str(result[0].status if known else item['status'])
        stats = [self.routes[item['category']], self.families[item['family']]]
        user_stats = self.user_routes.get(item['user'], {}).get('routes', {}).get(item['category'])
        if user_stats is not None: stats.append(user_stats)
        for counter in stats:
            counter['completed'] += int(complete)
            counter['interrupted'] += int(error or (known and result[1]))
            counter['status_codes'][status] = counter['status_codes'].get(status, 0) + 1
            if complete:
                duration = now - item['at']
                counter['response_seconds_sum'] += duration
                counter['response_seconds_max'] = max(counter['response_seconds_max'] or 0, duration)

    def sweep(self, now=None):
        now = time.time() if now is None else now
        for item in self.requests.values():
            response = item.get('ws_ref', lambda: None)()
            if response is not None and getattr(response, '_writer', None) is not None:
                row = self.rows.get(item['connection_id'])
                if row:
                    row['protocol'], row['connection_state'] = 'websocket', 'websocket'
        for key, row in list(self.rows.items()):
            transport = self.refs[key]()
            row['observed_duration'] = now - row['first_observed_at']
            closing = transport is None or transport.is_closing()
            # A closing transport may still have an OS FD. Count it separately until gone.
            sock = transport.get_extra_info('socket') if transport is not None else None
            gone = transport is None or sock is None or sock.fileno() < 0
            if gone:
                row['connection_state'], row['disconnected_at'] = 'closed', now
                row['close_reason'] = 'transport_release_observed_cause_unknown'
                ended = row['last_response_completed_at']
                if ended is not None and (ended < row['last_request_at'] or row['active_request_count'] or not row['request_body_consumed']): ended = None
                if row['protocol'] != 'websocket':
                    self.closed_idle[idle_bucket(now - ended if ended is not None else None)] += 1
                self.totals['closed'] += 1
                if self.event:
                    event = {k:v for k,v in row.items() if k != 'user_route_seen'}
                    event['idle_to_close_upper_bound'] = now-ended if ended is not None else None
                    event['close_observation_interval_seconds'] = now-row['last_observed_alive_at']
                    self.event('http_transport_closed', event)
                self.rows.pop(key); self.refs.pop(key)
                if transport is not None: self.by_transport.pop(transport, None)
                continue
            row['last_observed_alive_at'] = now
            if closing: row['connection_state'] = 'closing'
            elif not row['active_request_count'] and row['connection_state'] in ('response_written', 'idle_http', 'draining_http'):
                if not row['request_body_consumed'] or row['response_keep_alive'] is not True:
                    # aiohttp may still be draining an unread request body after write_eof.
                    # Without retaining its payload, subsequent drain completion is unknown.
                    row['connection_state'] = 'unknown'
                else: row['connection_state'] = 'draining_http' if transport.get_write_buffer_size() else 'idle_http'
            row['idle_duration'] = (now - row['last_response_completed_at']
                if row['connection_state'] == 'idle_http' and row['last_response_completed_at'] is not None else None)
        self.recent.append((now, self.totals['opened'], self.totals['closed']))

    def reclaim(self, seconds, hard):
        if not self.completion_adapter:
            return 0
        self.sweep()
        counts=collections.Counter()
        closed=0
        for key,row in sorted(self.rows.items(),key=lambda pair:pair[1]['idle_duration'] or 0):
            if (row['connection_state']!='idle_http' or row['protocol']!='http' or row['active_request_count']
                    or row['idle_duration'] is None or not row['request_body_consumed']):
                continue
            owners=row['authenticated_user_ids']
            if len(owners)==1:counts[owners[0]]+=1
            if row['idle_duration']<seconds and (len(owners)!=1 or counts[owners[0]]<=hard or row['idle_duration']<5):
                continue
            transport=self.refs[key]()
            if not transport or transport.is_closing() or transport.get_write_buffer_size():continue
            protocol=transport.get_protocol()
            if (getattr(protocol,'_request_in_progress',True) or getattr(protocol,'_messages',True)
                    or not getattr(protocol,'_waiter',None) or protocol._waiter.done()):continue
            transport.close()
            closed+=1
        return closed

    def snapshot(self):
        now = time.time()
        self.sweep(now)
        rows = copy.deepcopy(list(self.rows.values()))
        states = collections.Counter(r['connection_state'] for r in rows)
        idle = collections.Counter(idle_bucket(r['idle_duration']) if r['connection_state'] == 'idle_http'
            else 'active' if r['active_request_count'] else 'unknown' for r in rows if r['protocol'] != 'websocket')
        ordinary = [r for r in rows if r['protocol'] != 'websocket']
        distribution = collections.Counter('1' if r['request_count'] == 1 else '2-5' if r['request_count'] <= 5 else '6+' for r in ordinary)
        requests = sum(r['request_count'] for r in ordinary)
        summary = {'observed_connections':len(rows), 'ordinary_http_connections':len(ordinary), 'idle_http':states['idle_http'],
            'active_http':sum(states[s] for s in ('processing_http', 'sending_http', 'draining_http', 'upgrading')),
            'streaming_http':states['processing_media'] + states['sending_media'] + states['sending_stream'], 'websocket':states['websocket'],
            'unknown':states['unknown'], 'closing':states['closing'], 'states':dict(states),
            'idle_distribution':dict(idle), 'closed_idle_distribution':dict(self.closed_idle),
            'request_count_distribution':dict(distribution), 'single_request_connections':distribution['1'],
            'reused_connection_ratio':sum(r['request_count'] >= 2 for r in ordinary)/len(ordinary) if ordinary else None,
            'reused_request_ratio':(requests-len(ordinary))/requests if requests else None,
            'totals':dict(self.totals), 'dropped':self.dropped, 'tracking_complete':self.dropped == 0,
            'completion_adapter':self.completion_adapter, 'effective_keepalive_timeouts':sorted({r['effective_keepalive_timeout'] for r in rows if r['effective_keepalive_timeout'] is not None}),
            'unknown_identity_connections':sum(not r['authenticated_user_ids'] for r in rows),
            'shared_identity_connections':sum(r['identity_confidence'] == 'observed_multiple' for r in rows)}
        recent = next((p for p in self.recent if p[0] >= now-60), None)
        summary['recent_window_seconds'] = now-recent[0] if recent else None
        summary['opened_recent'] = self.totals['opened']-recent[1] if recent else None
        summary['closed_recent'] = self.totals['closed']-recent[2] if recent else None
        routes = copy.deepcopy(self.routes)
        for category, stats in routes.items():
            live = [r for r in rows if category in r['route_category_counts']]
            stats.update(live_connections=len(live), idle_connections=sum(r['connection_state'] == 'idle_http' for r in live),
                active_requests=sum(i['category'] == category for i in self.requests.values()),
                average_requests_per_connection=stats['requests']/stats['connections'] if stats['connections'] else None)
        return {'summary':summary, 'connections':rows, 'routes':routes, 'route_families':copy.deepcopy(self.families), 'user_routes':copy.deepcopy(self.user_routes),
                'observed_at':now, 'process_lifecycle_id':self.lifecycle}

    def clear(self):
        self.by_transport.clear(); self.refs.clear(); self.rows.clear(); self.requests.clear()
