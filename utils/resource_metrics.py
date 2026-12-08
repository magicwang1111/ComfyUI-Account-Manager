"""Read-only Linux process sampling. No scheduler imports or network requests."""
import collections
import hashlib
import ipaddress
import os
from pathlib import Path
import socket
import stat
import time

VIDEO = {'.mp4', '.webm', '.mov', '.mkv', '.avi', '.m4v'}
AUDIO = {'.mp3', '.wav', '.ogg', '.flac', '.m4a', '.aac'}
IMAGE = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp'}
STATES = {'01': 'ESTABLISHED', '02': 'SYN_SENT', '03': 'SYN_RECV', '04': 'FIN_WAIT1',
          '05': 'FIN_WAIT2', '06': 'TIME_WAIT', '07': 'CLOSE', '08': 'CLOSE_WAIT',
          '09': 'LAST_ACK', '0A': 'LISTEN', '0B': 'CLOSING'}


def process_ids(proc=Path('/proc')):
    result = {}
    for path in proc.iterdir():
        if not path.name.isdigit():
            continue
        try:
            args = (path / 'cmdline').read_bytes().decode(errors='replace').split('\0')
            if 'main.py' in args and '--port' in args:
                port = int(args[args.index('--port') + 1])
                if 8180 <= port <= 8187:
                    result.setdefault(port, []).append(int(path.name))
        except (OSError, ValueError, IndexError):
            continue
    return result


def fd_kind(target, mode=0):
    clean = target.removesuffix(' (deleted)')
    ext = Path(clean).suffix.lower()
    if target.startswith('socket:'): return 'socket'
    if target.startswith('pipe:'): return 'pipe'
    if target.startswith('anon_inode:'): return 'anonymous_inode'
    if clean.endswith(('.sqlite3-wal', '.sqlite-wal', '.db-wal')): return 'sqlite_wal'
    if clean.endswith(('.sqlite3-shm', '.sqlite-shm', '.db-shm')): return 'sqlite_shm'
    if ext in {'.sqlite', '.sqlite3', '.db'}: return 'sqlite'
    if ext in VIDEO: return 'video'
    if ext in AUDIO: return 'audio'
    if ext in IMAGE: return 'image'
    return 'file' if stat.S_ISREG(mode) else 'other'


def redacted_path(target):
    clean = target.removesuffix(' (deleted)')
    return hashlib.sha256(clean.encode()).hexdigest()[:16] + Path(clean).suffix[:12].lower()


def endpoint(value):
    address, port = value.split(':')
    raw = bytes.fromhex(address)
    raw = b''.join(raw[i:i+4][::-1] for i in range(0, len(raw), 4))
    return socket.inet_ntop(socket.AF_INET if len(raw) == 4 else socket.AF_INET6, raw), int(port, 16)


def connections(process, inodes, port):
    rows, time_wait, errors = [], 0, []
    for name in ('tcp', 'tcp6'):
        try:
            lines = (process / 'net' / name).read_text().splitlines()[1:]
        except OSError:
            errors.append(name)
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 10: continue
            state = STATES.get(fields[3], 'OTHER')
            if state == 'TIME_WAIT':
                time_wait += 1  # network namespace reference, never process-owned FDs
                continue
            if fields[9] not in inodes: continue
            local, local_port = endpoint(fields[1])
            remote, remote_port = endpoint(fields[2])
            ip = ipaddress.ip_address(remote)
            if getattr(ip, 'ipv4_mapped', None): ip = ip.ipv4_mapped
            direction = 'listen' if state == 'LISTEN' else ('inbound' if local_port == port else 'outbound')
            scope = 'loopback' if ip.is_loopback else ('private_peer' if ip.is_private else 'public_peer')
            rows.append({'inode': fields[9], 'fds': inodes[fields[9]], 'local_ip': local,
                         'local_port': local_port, 'remote_ip': remote, 'remote_port': remote_port,
                         'state': state, 'direction': direction, 'peer_scope': scope,
                         'connection_type': 'unknown', 'connected_at': None,
                         'last_receive_at': None, 'last_send_at': None})
    return rows, time_wait, errors


def sample_process(pid, port, proc=Path('/proc'), now=None):
    now = time.time() if now is None else now
    process = proc / str(pid)
    fields = (process / 'stat').read_text().rsplit(')', 1)[1].split()
    ticks = os.sysconf('SC_CLK_TCK')
    boot = int(next(l.split()[1] for l in (proc / 'stat').read_text().splitlines() if l.startswith('btime ')))
    started = boot + int(fields[19]) / ticks
    limits = next(l.split()[3:5] for l in (process / 'limits').read_text().splitlines() if l.startswith('Max open files'))
    soft, hard = [None if x == 'unlimited' else int(x) for x in limits]
    counts, opened, inodes = collections.Counter(), collections.Counter(), {}
    deleted, vanished = 0, 0
    fds = list((process / 'fd').iterdir())
    for fd in fds:
        try:
            target = os.readlink(fd)
            mode = 0 if target.startswith(('socket:', 'pipe:', 'anon_inode:')) else fd.stat().st_mode
        except OSError:
            vanished += 1
            continue
        kind = fd_kind(target, mode)
        counts[kind] += 1
        deleted += target.endswith(' (deleted)')
        if kind == 'socket': inodes.setdefault(target[8:-1], []).append(int(fd.name))
        elif kind in {'file', 'video', 'audio', 'image', 'sqlite', 'sqlite_wal', 'sqlite_shm'}:
            opened[(redacted_path(target), kind)] += 1
    tcp, time_wait, errors = connections(process, inodes, port)
    # A process can exit/reuse its PID during sampling. Do not mix lifecycles.
    if (process / 'stat').read_text().rsplit(')', 1)[1].split()[19] != fields[19]:
        raise ProcessLookupError(pid)
    return {'at': now, 'instance_port': port, 'pid': pid, 'started_at': started,
            'lifecycle': f'{pid}:{fields[19]}', 'uptime_seconds': now - started,
            'cpu_seconds': (int(fields[11]) + int(fields[12])) / ticks, 'cpu_percent': None,
            'rss_bytes': int(fields[21]) * os.sysconf('SC_PAGE_SIZE'),
            'fd_soft': soft, 'fd_hard': hard, 'fd_total': len(fds),
            'fd_ratio': len(fds) / soft if soft else None, 'fd_categories': dict(counts),
            'deleted_open': deleted, 'vanished_during_sample': vanished,
            'files_top10': [{'file': key[0], 'kind': key[1], 'count': count} for key, count in opened.most_common(10)],
            'tcp': tcp, 'tcp_states': dict(collections.Counter(r['state'] for r in tcp)),
            'tcp_directions': {direction: sum(r['direction'] == direction for r in tcp)
                               for direction in ('inbound', 'outbound', 'listen')},
            'namespace_time_wait': time_wait, 'tcp_errors': errors, 'tcp_complete': not errors}


class ResourceHistory:
    def __init__(self):
        self.points = collections.deque(maxlen=7202)
        self.lifecycle = None
        self.peak = 0
        self.first_seen = {}
        self.file_peaks = collections.OrderedDict()

    def update(self, row):
        if row['lifecycle'] != self.lifecycle:
            self.points.clear()
            self.first_seen.clear()
            self.file_peaks.clear()
            self.peak = 0
            self.lifecycle = row['lifecycle']
        now = row['at']
        previous = self.points[-1] if self.points else None
        row['cpu_percent'] = (100 * (row['cpu_seconds'] - previous[2]) / (now - previous[0])
                              if previous and now > previous[0] else None)
        self.peak = max(self.peak, row['fd_total'])
        row['fd_peak'] = self.peak
        row['fd_growth'] = {}
        for seconds in (300, 1800, 3600):
            older = next((p for p in reversed(self.points) if p[0] <= now - seconds), None)
            row['fd_growth'][str(seconds)] = row['fd_total'] - older[1] if older and now - seconds - older[0] <= 90 else None
        self.points.append((now, row['fd_total'], row['cpu_seconds']))
        while self.points and self.points[0][0] < now - 3660: self.points.popleft()
        seen = {}
        for conn in row['tcp']:
            key = (conn['inode'], conn['local_ip'], conn['local_port'], conn['remote_ip'], conn['remote_port'])
            conn['first_seen_at'] = seen[key] = self.first_seen.get(key, now)
            conn['observed_seconds'] = now - seen[key]
        self.first_seen = seen
        for file in row.get('files_top10', []):
            key = file['file']
            file['sampled_peak'] = self.file_peaks[key] = max(self.file_peaks.get(key, 0), file['count'])
            self.file_peaks.move_to_end(key)
        while len(self.file_peaks) > 1024: self.file_peaks.popitem(last=False)
        return row
