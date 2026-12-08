"""Lightweight sampling and non-atomic OS/HTTP correlation, separate from business work."""
import collections
import copy
import os
import time


def light_fd_count():
    try: return len(os.listdir('/proc/self/fd'))
    except OSError: return None


def correlate_http(resource, http):
    by_fd = {r['socket_fd']:r for r in http['connections'] if r['socket_fd'] is not None}
    composition = collections.Counter()
    for tcp in resource.get('tcp', []):
        if tcp['direction'] != 'inbound': continue
        match = None
        for fd in tcp['fds']:
            row = by_fd.get(fd)
            if row and (row['local_address'], row['local_port'], row['remote_address'], row['remote_port']) == (
                    tcp['local_ip'], tcp['local_port'], tcp['remote_ip'], tcp['remote_port']):
                match = row
                break
        state = match['connection_state'] if match else 'unclassified_tcp'
        composition[state] += 1
        tcp['http_state'] = state
        if match:
            tcp['http_connection_id'] = match['connection_id']
            tcp['classification_evidence'] = 'transport_fd_and_tuple_non_atomic_sample'
            match['socket_inode_sampled'] = tcp['inode']
    http['summary']['os_inbound_composition'] = dict(composition)
    http['summary']['os_correlation_evidence'] = 'non_atomic_fd_tuple_match_reuse_race_possible'
    http['summary']['os_tcp_complete'] = resource.get('tcp_complete')


class HTTPPeaks:
    def __init__(self):
        self.points = collections.deque(maxlen=62)
        self.day, self.daily_peak = None, None
        self.last_signal = {}
        self.current = None

    def observe(self, fd, http, soft=None, now=None):
        now = time.time() if now is None else now
        day = int((now + 8 * 3600) // 86400)  # Business day: Asia/Shanghai (UTC+8).
        if day != self.day: self.day, self.daily_peak = day, None
        if fd is not None: self.daily_peak = max(self.daily_peak or 0, fd)
        states = collections.Counter(r['connection_state'] for r in http.rows.values())
        point = {'at':now, 'fd':fd, 'http_connections':len(http.rows), 'idle_http':states['idle_http'],
                 'opened':http.totals['opened'], 'closed':http.totals['closed'],
                 'single_request':sum(r['request_count'] == 1 and r.get('protocol') != 'websocket' for r in http.rows.values()),
                 'routes':{k:v['connections'] for k,v in getattr(http, 'routes', {}).items()}}
        self.points.append(point)
        minute = [p for p in self.points if now-p['at'] <= 60]
        ten = next((p for p in self.points if now-p['at'] <= 10), point)
        values = [p['fd'] for p in minute if p['fd'] is not None]
        first = minute[0]
        growth = fd-first['fd'] if fd is not None and first['fd'] is not None else None
        span = now-first['at']
        rate = growth/span if growth is not None and span >= 5 else None
        self.current = {'at':now, 'window_seconds':span, 'samples':len(minute),
            'fd':{'min':min(values) if values else None, 'max':max(values) if values else None,
                  'mean':sum(values)/len(values) if values else None, 'last':fd},
            'fd_today_peak':self.daily_peak, 'day_timezone':'Asia/Shanghai',
            'opened_recent':point['opened']-first['opened'], 'closed_recent':point['closed']-first['closed'],
            'fd_growth_per_second_estimate':rate,
            'seconds_to_fd_limit_estimate':max(0,soft-fd)/rate if soft and fd is not None and rate is not None and rate > 0 else None,
            'prediction_evidence':'short_window_linear_extrapolation_not_forecast',
            'http_connections':point['http_connections'], 'idle_http':point['idle_http']}
        self.current['http_window'] = {key:{'min':min(p[key] for p in minute), 'max':max(p[key] for p in minute),
            'mean':sum(p[key] for p in minute)/len(minute), 'last':point[key]}
            for key in ('http_connections', 'idle_http', 'single_request')}
        conditions = {
            'http_connections_surge':point['opened']-ten['opened'] >= int(os.getenv('AM_HTTP_SURGE_10S', '100')),
            'fd_surge':growth is not None and growth >= int(os.getenv('AM_HTTP_FD_SURGE_60S', '300')),
            'many_single_request_connections':point['single_request'] >= int(os.getenv('AM_HTTP_SINGLE_WARN', '300')),
            'route_connections_surge':any(n-ten['routes'].get(k, 0) >= int(os.getenv('AM_HTTP_ROUTE_SURGE_10S', '100'))
                                          for k,n in point['routes'].items()),
            'fd_exhaustion_soon_estimate':bool(soft) and fd is not None and fd/soft >= .7
                and self.current['seconds_to_fd_limit_estimate'] is not None
                and self.current['seconds_to_fd_limit_estimate'] <= float(os.getenv('AM_HTTP_EXHAUSTION_WARN_SECONDS', '600')),
        }
        signals = []
        for key, present in conditions.items():
            if present and now-self.last_signal.get(key, 0) >= float(os.getenv('AM_HTTP_DIAGNOSTIC_COOLDOWN', '300')):
                signals.append(key); self.last_signal[key] = now
        self.current['conditions'] = [key for key,present in conditions.items() if present]
        return signals

    def snapshot(self): return copy.deepcopy(self.current)
