"""Request-scoped stream observation. No global aiohttp patches or body copies."""
import asyncio
import collections
import contextlib
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import uuid

from aiohttp import web, streams

from ..monitor.connection_storage import atomic_json
from .port_leases import DEFAULTS
from .port_policy import same_origin, small_json


LOG = logging.getLogger(__name__)
# Audited local ingress routes. Non-upload multipart APIs are deliberately excluded.
INGRESS = {'/upload/image', '/upload/mask', '/easyuse/upload/csv', '/assets'}


class Upload:
    def __init__(self, request, port, config, clock=time.perf_counter):
        self.clock, self.config = clock, dict(config)
        self.start = clock()
        self.first = self.last = self.body_done = None
        self.file_first = self.file_last = None
        self.body_bytes = self.file_bytes = 0
        self.samples = collections.deque(maxlen=64)
        self.samples.append((self.start, 0, 0))
        self.curve = []
        self.peak = self.longest_stall = 0
        self.low_since = None
        self.slow = False
        self.status = None
        self.error = None
        self.ended = None
        self.files = []
        self.file_count = 0
        self.files_complete = 0
        self.file_coverage = False
        self.encoded_file = False
        self.row = {'upload_id': uuid.uuid4().hex, 'authenticated_user_id': request.get('user_id'),
                    'authenticated_username': request.get('user'), 'instance_port': port,
                    'route': request.path.removeprefix('/api'), 'method': request.method,
                    'upload_method': request.content_type, 'direction': 'authenticated_ingress',
                    'started_at': time.time(), 'expected_body_bytes': request.content_length,
                    'source_ip': request.remote, 'target_port': None, 'logical_upload_id': None,
                    'http_timing': request.get('am_http_timing'),
                    'page_id': None, 'client': None, 'retry': None,
                    'save_started_at': None, 'save_completed_at': None,
                    'processing_completed_at': None, 'response_completed_at': None}

    def body(self, count):
        now = self.clock()
        if count:
            if self.first is None: self.first = now
            if self.last is not None: self.longest_stall = max(self.longest_stall, now-self.last)
            self.last = now
            self.body_bytes += count

    def file(self, count):
        now = self.clock()
        if count:
            if self.file_first is None: self.file_first = now
            self.file_last = now
            self.file_bytes += count

    def rate(self, seconds, now=None, file=False):
        now = self.clock() if now is None else now
        last = self.file_last if file else self.last
        if last is None or now-last >= seconds: return 0.
        cutoff = max(self.start, now-seconds)
        before = self.samples[0]
        for sample in self.samples:
            if sample[0] > cutoff: break
            before = sample
        total = self.file_bytes if file else self.body_bytes
        elapsed = now-before[0]
        return max(0., (total-before[2 if file else 1])/elapsed) if elapsed > 0 else None

    def sample(self):
        now = self.clock()
        rate = self.rate(5, now)
        self.peak = max(self.peak, rate or 0)
        receiving = self.body_done is None and self.ended is None
        if receiving:
            self.longest_stall = max(self.longest_stall, now-(self.last or self.start))
            if (self.file_bytes if self.file_coverage else self.body_bytes) >= self.config['upload_min_bytes'] and rate < self.config['upload_slow_bytes_per_second']:
                if self.low_since is None: self.low_since = now
                if now-self.low_since >= self.config['upload_slow_seconds']: self.slow = True
            else: self.low_since = None
        if self.config['upload_keep_curves']:
            self.curve.append([round(now-self.start, 3), self.body_bytes, self.file_bytes, rate])
            if len(self.curve) > 360: self.curve = self.curve[::2]
        self.samples.append((now, self.body_bytes, self.file_bytes))

    def snapshot(self):
        now = self.ended or self.clock()
        duration = now-self.start
        receive_seconds = (self.body_done or now)-self.start
        average = self.body_bytes/receive_seconds if receive_seconds>0 else None
        file_seconds = self.file_last-self.file_first if self.file_last is not None else None
        file_average = self.file_bytes/file_seconds if file_seconds and file_seconds>0 and not self.encoded_file else None
        rate = self.rate(5, now) if self.body_done is None and self.ended is None else None
        expected = self.row['expected_body_bytes']
        idle = now-(self.last or self.start)
        stalled = self.body_done is None and self.ended is None and idle>=self.config['upload_stall_seconds']
        stamp = lambda value: self.row['started_at']+value-self.start if value is not None else None
        stage = ('completed' if self.status and self.status<400 and not self.error else 'failed') if self.ended else (
            'processing' if self.body_done is not None else 'receiving')
        data = {**self.row, 'body_bytes':self.body_bytes, 'file_bytes':self.file_bytes if self.file_coverage and not self.encoded_file else None,
                'file_count':self.file_count if self.file_coverage else None, 'files':self.files,
                'files_complete':self.files_complete, 'observation':'server_application_read',
                'first_body_at':stamp(self.first), 'first_file_at':stamp(self.file_first),
                'last_data_at':stamp(self.last), 'body_completed_at':stamp(self.body_done),
                'file_completed_at':stamp(self.file_last) if self.files_complete == self.file_count and self.file_count else None,
                'handler_completed_at':stamp(self.ended), 'duration_seconds':duration,
                'receive_seconds':receive_seconds, 'file_receive_seconds':file_seconds,
                'post_receive_seconds':now-self.body_done if self.body_done is not None else None,
                'body_rate_5s':rate, 'body_rate_30s':self.rate(30, now) if rate is not None else None,
                'file_rate_5s':self.rate(5, now, file=True) if rate is not None and self.file_coverage and not self.encoded_file else None,
                'body_average_bps':average, 'file_average_bps':file_average,
                'server_effective_bps':self.file_bytes/duration if duration>0 and self.file_coverage and not self.encoded_file else None,
                'peak_body_bps':self.peak, 'longest_stall_seconds':self.longest_stall,
                'idle_seconds':idle if self.body_done is None else None,
                'body_progress':min(1, self.body_bytes/expected) if expected else None,
                'eta_seconds':max(0,expected-self.body_bytes)/rate if expected and rate else None,
                'stage':stage, 'http_status':self.status, 'error':self.error,
                'success':False if self.error else self.status<400 if self.status is not None else None,
                'slow':self.slow, 'stalled':stalled,
                'alert':self.config['upload_alerts_enabled'] and (self.slow or stalled),
                'curve':list(self.curve)}
        data['diagnostics'] = diagnose(data, self.config)
        return data


def diagnose(row, config):
    result = []
    def add(code, evidence, confidence='observed'):
        result.append({'code':code, 'evidence':evidence, 'confidence':confidence})
    if row.get('slow'): add('slow_receive', f"服务端读取速度持续低于 {config['upload_slow_bytes_per_second']/1e6:g} MB/s；不能据此认定用户网络故障。")
    if row.get('longest_stall_seconds',0)>=config['upload_stall_seconds']:
        add('receive_stall', f"接收阶段最长未观察到读取增量 {row['longest_stall_seconds']:.1f} 秒，可能涉及网络或应用未读取。")
    if (row.get('post_receive_seconds') or 0)>5:
        add('post_receive_slow', f"请求体读取完成后到处理函数返回 {row['post_receive_seconds']:.1f} 秒；包含保存、校验和后续处理，不能单独归因磁盘。")
    if row.get('error') == 'cancelled': add('cancelled', '处理协程被取消；无法仅凭服务端证明由用户主动取消。')
    if row.get('error') in ('connection', 'timeout'): add(row['error'], '读取出现连接异常或超时。')
    if (row.get('http_status') or 0)>=400: add('server_rejected', f"HTTP {row['http_status']}；具体原因请对照业务日志。")
    client = row.get('client') or {}
    if client.get('before_request_ms',0)>5000: add('client_before_request', f"浏览器声明请求前等待 {client['before_request_ms']/1000:.1f} 秒。", 'client_reported')
    if client.get('send_ms',0)>0 and client.get('file_bytes',0)>=config['upload_min_bytes'] and client['file_bytes']/client['send_ms']*1000<config['upload_slow_bytes_per_second']:
        add('client_send_slow', '浏览器声明的发送阶段有效速度偏低，发送完成不代表源服务器接收完成。', 'client_reported')
    if client.get('wait_response_ms',0)>5000: add('client_wait_response', f"浏览器声明发送后等待响应 {client['wait_response_ms']/1000:.1f} 秒。", 'client_reported')
    if client.get('total_ms',0)/1000 > (row.get('duration_seconds') or 0)+10:
        add('possible_proxy_wait', '浏览器总耗时显著大于源服务器处理耗时；可能有前端等待、排队或代理缓冲。', 'possible')
    if not result: add('insufficient_evidence', '当前没有足够证据定位异常。网卡带宽、磁盘、外部转发和客户端阶段未观测时均不推断。', 'unknown')
    return result


class ObservedStream(streams.AsyncStreamReaderMixin):
    """Delegate each read exactly once; preserve backpressure and unread accounting."""
    def __init__(self, source, upload, guard):
        self.source, self.upload, self.guard = source, upload, guard
        self.pushed_back = 0

    def __getattr__(self, name): return getattr(self.source, name)

    def record(self, data):
        skip = min(len(data), self.pushed_back)
        self.pushed_back -= skip
        self.guard(self.upload.body, len(data)-skip)
        if self.source.at_eof() and self.upload.body_done is None:
            self.upload.body_done = self.upload.clock()
            self.guard(self.upload.sample)
        return data

    def unread_data(self, data):
        self.pushed_back += len(data)
        return self.source.unread_data(data)

    async def read(self, n=-1): return self.record(await self.source.read(n))
    async def readany(self): return self.record(await self.source.readany())
    async def readline(self, *args, **kwargs): return self.record(await self.source.readline(*args, **kwargs))
    async def readuntil(self, *args, **kwargs): return self.record(await self.source.readuntil(*args, **kwargs))
    async def readexactly(self, n):
        try: return self.record(await self.source.readexactly(n))
        except asyncio.IncompleteReadError as exc:
            self.record(exc.partial)
            raise
    async def readchunk(self):
        data, end = await self.source.readchunk()
        return self.record(data), end
    def read_nowait(self, n=-1): return self.record(self.source.read_nowait(n))


def observe_multipart(reader, upload, guard):
    next_part = reader.next
    async def observed_next():
        part = await next_part()
        if part is None: return None
        if not hasattr(part, 'filename'):
            observe_multipart(part, upload, guard)
            return part
        if part.filename is None: return part
        upload.file_coverage = True
        if part.headers.get('Content-Transfer-Encoding', '').lower() not in ('', 'binary', '8bit', '7bit') or part.headers.get('Content-Encoding'):
            upload.encoded_file = True
        upload.file_count += 1
        # No raw name/path leaves the request. Limit metadata even for many parts.
        suffix = Path(part.filename.replace('\\','/')).suffix.lower()
        suffix = suffix if re.fullmatch(r'\.[a-z0-9]{1,12}', suffix) else ''
        if len(upload.files)<64:
            mime = part.headers.get('Content-Type', '')
            upload.files.append({'name':'素材'+suffix, 'extension':suffix,
                                 'mime':mime if re.fullmatch(r'[a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+',mime) else None})
        read_chunk, read_line = part.read_chunk, part.readline
        finished = False
        async def observe(fn, *args, **kwargs):
            nonlocal finished
            data = await fn(*args, **kwargs)
            guard(upload.file, len(data))
            if part.at_eof() and not finished:
                finished = True
                upload.files_complete += 1
            return data
        part.read_chunk = lambda *args, **kwargs: observe(read_chunk, *args, **kwargs)
        part.readline = lambda *args, **kwargs: observe(read_line, *args, **kwargs)
        return part
    reader.next = observed_next
    return reader


class UploadStore:
    def __init__(self, root, port):
        self.root, self.port = Path(root), port

    def persist(self, active, completed, config):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic_json(self.root/f'uploads-{self.port}.json', {'at':time.time(), 'port':self.port, 'active':active})
        path = self.root/f'uploads-{self.port}.sqlite3'
        with contextlib.closing(sqlite3.connect(path, timeout=.5)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA max_page_count=65536')  # 256 MiB at default page size; no unbounded archive.
            db.execute('CREATE TABLE IF NOT EXISTS uploads(id TEXT PRIMARY KEY, at REAL, owner TEXT, updated REAL, data TEXT)')
            db.execute('CREATE INDEX IF NOT EXISTS uploads_time ON uploads(at)')
            db.execute('CREATE INDEX IF NOT EXISTS uploads_owner ON uploads(owner,at)')
            now = time.time()
            with db:
                db.execute('DELETE FROM uploads WHERE at<?', (now-config['upload_retention_days']*86400,))
                reserve=max(0,20000-len(active)-len(completed))
                db.execute('DELETE FROM uploads WHERE id IN (SELECT id FROM uploads ORDER BY at DESC LIMIT -1 OFFSET ?)', (reserve,))
                if db.execute('PRAGMA page_count').fetchone()[0]-db.execute('PRAGMA freelist_count').fetchone()[0]>60000:
                    db.execute('DELETE FROM uploads WHERE id IN (SELECT id FROM uploads ORDER BY at LIMIT 1000)')
                for row in active+completed:
                    timing=row.get('http_timing') or {}
                    row['request_entered_at']=timing.get('request_entered_at')
                    row['response_completed_at']=timing.get('response_completed_at')
                db.executemany('INSERT OR REPLACE INTO uploads VALUES(?,?,?,?,?)',
                    [(r['upload_id'],r['started_at'],r['authenticated_user_id'],now,json.dumps(r,ensure_ascii=False)) for r in active+completed])
                db.execute('DELETE FROM uploads WHERE at<?', (now-config['upload_retention_days']*86400,))
                db.execute('DELETE FROM uploads WHERE id IN (SELECT id FROM uploads ORDER BY at DESC LIMIT -1 OFFSET 20000)')
            os.chmod(path, 0o600)

    def query(self, start, end, owner=None, port=None, limit=2000):
        records = {}
        partial = False
        for path in list(self.root.glob('uploads-*.sqlite3'))[:64]:
            if port is not None and path.stem != f'uploads-{port}': continue
            try:
                with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.25)) as db:
                    sql = 'SELECT data,updated FROM uploads WHERE at>=? AND at<=?'
                    args = [start,end]
                    if owner: sql += ' AND owner=?'; args.append(owner)
                    sql += ' ORDER BY at DESC LIMIT ?'; args.append(limit+1)
                    for index, (raw, updated) in enumerate(db.execute(sql,args)):
                        if index>=limit:
                            partial=True
                            break
                        row = json.loads(raw)
                        if row['stage'] in ('receiving','processing') and time.time()-updated>10:
                            row.update(stage='unknown_interrupted', success=None, body_rate_5s=None, body_rate_30s=None,
                                       file_rate_5s=None, stalled=False, error='process_or_observation_lost')
                        records[row['upload_id']] = row
                if len(records)>limit:
                    records=dict(sorted(records.items(),key=lambda item:item[1]['started_at'],reverse=True)[:limit])
                    partial=True
            except (sqlite3.Error, OSError, ValueError): partial = True
        for path in list(self.root.glob('uploads-*.json'))[:64]:
            if port is not None and path.stem != f'uploads-{port}': continue
            try:
                if path.stat().st_size>8_000_000: partial=True; continue
                snapshot = json.loads(path.read_text(encoding='utf-8'))
                if time.time()-snapshot['at']>6: continue
                for row in snapshot['active']:
                    if start<=row['started_at']<=end and (not owner or row['authenticated_user_id']==owner): records[row['upload_id']]=row
                if len(records)>limit:
                    records=dict(sorted(records.items(),key=lambda item:item[1]['started_at'],reverse=True)[:limit])
                    partial=True
            except (OSError, ValueError, KeyError): partial=True
        rows = sorted(records.values(),key=lambda r:r['started_at'],reverse=True)
        return rows[:limit], partial or len(rows)>limit


class UploadMonitor:
    def __init__(self, root, port, policy, resource=None):
        self.store, self.policy, self.port = UploadStore(root,port), policy, port
        self.resource = resource
        self.config = dict(DEFAULTS)
        if os.getenv('AM_UPLOAD_MONITOR_ENABLED') == '0': self.config['upload_monitor_enabled'] = False
        self.active = {}
        self.completed = collections.deque(maxlen=1024)
        self.failures = self.dropped = 0
        self.persist_batches = self.persist_rows = 0
        self.last_maintenance = 0
        self.flush_lock = asyncio.Lock()
        self.task = None

    def guard(self, fn, *args):
        try: return fn(*args)
        except Exception:
            self.failures += 1
            if self.failures in (1,10,100): LOG.warning('Upload monitor degraded (%s errors)',self.failures)

    def begin(self, request):
        if len(self.active)>=256:
            self.dropped+=1
            return None
        upload = Upload(request,self.port,self.config)
        self.active[upload.row['upload_id']] = upload
        request['am_upload_id'] = upload.row['upload_id']
        # aiohttp 3.x request-local adapter. The parser, read loop, body size limits,
        # temporary file creation and original handler remain unchanged.
        original = request._payload
        observed = ObservedStream(original,upload,self.guard)
        request._payload = observed
        request._cache['content'] = observed
        multipart = request.multipart
        async def observed_multipart():
            return observe_multipart(await multipart(),upload,self.guard)
        request.multipart = observed_multipart
        return upload

    def finish(self, upload):
        upload.ended = upload.clock()
        upload.sample()
        row = upload.snapshot()
        if self.resource is not None:
            row['resource'] = {key:self.resource.last_resource.get(key) for key in (
                'at','instance_port','pid','cpu_percent','rss_bytes','fd_total','fd_soft','fd_ratio','tcp_states')}
            row['resource_note'] = '最近已有资源采样，不是上传专用采样；按采样时间对照'
        if len(self.completed)==self.completed.maxlen: self.dropped+=1
        self.completed.append(row)
        self.active.pop(upload.row['upload_id'],None)

    def middleware(self):
        @web.middleware
        async def monitor(request, handler):
            path = request.path.removeprefix('/api')
            if (not self.config['upload_monitor_enabled'] or not request.get('user_id')
                or request.get('am_trusted_service') or request.method not in ('POST','PUT') or path not in INGRESS):
                return await handler(request)
            upload = self.guard(self.begin,request)
            if upload is None: return await handler(request)
            try:
                response = await handler(request)
                upload.status = response.status
                response.headers['X-AM-Upload-ID'] = upload.row['upload_id']
                return response
            except web.HTTPException as exc:
                upload.status = exc.status
                exc.headers['X-AM-Upload-ID'] = upload.row['upload_id']
                raise
            except asyncio.CancelledError:
                upload.error='cancelled'; raise
            except (ConnectionError, asyncio.IncompleteReadError):
                upload.error='connection'; raise
            except TimeoutError:
                upload.error='timeout'; raise
            except Exception:
                upload.error='handler_failed'; raise
            finally: self.guard(self.finish,upload)
        return monitor

    async def flush(self):
        async with self.flush_lock:
            await self._flush()

    async def _flush(self):
        rows = list(self.completed)
        active = [u.snapshot() for u in self.active.values()]
        if not rows and not active and time.monotonic()-self.last_maintenance<3600: return
        # Two-second batches, never block the event loop or write per chunk.
        pending=asyncio.create_task(asyncio.to_thread(self.store.persist,active,rows,self.config))
        try: await asyncio.shield(pending)
        except asyncio.CancelledError:
            await pending
            raise
        self.last_maintenance=time.monotonic()
        self.persist_batches += 1
        self.persist_rows += len(active)+len(rows)
        for _ in rows: self.completed.popleft()

    async def loop(self):
        tick=0
        while True:
            try:
                if tick%2==0:
                    self.config = await asyncio.to_thread(self.policy.store.config)
                    if os.getenv('AM_UPLOAD_MONITOR_ENABLED') == '0': self.config['upload_monitor_enabled'] = False
                for upload in list(self.active.values()): self.guard(upload.sample)
                if tick%2==0: await self.flush()
            except (OSError,sqlite3.Error,ValueError): self.failures+=1
            tick+=1
            await asyncio.sleep(1)

    async def start(self, app):
        self.task = asyncio.create_task(self.loop())

    async def prepared(self, request, response):
        self.guard(self._prepared,request,response)

    def _prepared(self, request, response):
        upload_id=request.get('am_upload_id')
        if not upload_id: return
        response.headers['X-AM-Upload-ID']=upload_id
        row=next((r for r in reversed(self.completed) if r['upload_id']==upload_id),None)
        if row is not None:
            row['http_status']=response.status
            row['response_headers_at']=time.time()
            row['success']=response.status<400 and not row['error']
            row['diagnostics']=diagnose(row,self.config)

    async def stop(self, app):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError): await self.task
        with contextlib.suppress(OSError,sqlite3.Error): await self.flush()

    async def query(self, request):
        self.policy.require_admin(request)
        try:
            end=float(request.query.get('to',time.time()))
            start=float(request.query.get('from',end-86400))
            if not math.isfinite(start+end) or start>end or end-start>90*86400: raise ValueError()
            port=int(request.query['port']) if request.query.get('port') else None
            offset=int(request.query.get('offset','0'))
            if offset<0 or offset>2000: raise ValueError()
        except ValueError: raise web.HTTPBadRequest(reason='Invalid filter')
        rows,partial=await asyncio.to_thread(self.store.query,start,end,request.query.get('user_id'),port)
        # Include this process before the next persistence tick.
        current={r['upload_id']:r for r in rows}
        for u in self.active.values():
            r=u.snapshot()
            if start<=r['started_at']<=end and (not port or port==self.port) and (not request.query.get('user_id') or r['authenticated_user_id']==request.query['user_id']): current[r['upload_id']]=r
        rows=list(current.values())
        for row in rows:
            if row.get('slow'):
                finish=row.get('handler_completed_at') or time.time()
                peers={r['authenticated_user_id'] for r in rows if r['upload_id']!=row['upload_id']
                       and r['started_at']<finish and (r.get('handler_completed_at') or time.time())>row['started_at']}
                peers.discard(row['authenticated_user_id'])
                if peers:
                    row['diagnostics']=[d for d in row['diagnostics'] if d['code']!='possible_competition']
                    row['diagnostics'].append({'code':'possible_competition','confidence':'possible',
                        'evidence':f'当前查询样本内有 {len(peers)} 个其他账号的上传时间重叠；可能存在资源竞争，不能仅此认定带宽饱和。'})
        size_group=request.query.get('size_group')
        if size_group:
            bounds={'small':(0,1e6),'medium':(1e6,1e7),'large':(1e7,1e8),'huge':(1e8,1e9),'giant':(1e9,float('inf'))}
            if size_group not in bounds: raise web.HTTPBadRequest(reason='size_group')
            low,high=bounds[size_group]
            rows=[r for r in rows if r.get('file_bytes') is not None and low<=r['file_bytes']<high]
        result=report(rows,start,end)
        result.update(partial=partial, failures=self.failures, dropped=self.dropped, generated_at=time.time(),
                      persist_batches=self.persist_batches, persist_rows=self.persist_rows)
        detail=request.query.get('upload_id')
        if detail:
            found=next((r for r in rows if r['upload_id']==detail),None)
            if found is None: raise web.HTTPNotFound()
            if request.query.get('include_ip')!='1': found={k:v for k,v in found.items() if k!='source_ip'}
            return web.json_response(found,headers={'Cache-Control':'no-store'})
        for r in rows:
            r.pop('source_ip',None); r.pop('curve',None)
        result['history']=sorted([r for r in rows if r['stage'] not in ('receiving','processing')],key=lambda r:r['started_at'],reverse=True)[offset:offset+100]
        return web.json_response(result,headers={'Cache-Control':'no-store'})

    async def client(self, request):
        if not request.get('user_id'): raise web.HTTPUnauthorized()
        same_origin(request)
        data=await small_json(request)
        upload_id=data.get('upload_id')
        if not isinstance(upload_id,str) or not re.fullmatch('[a-f0-9]{32}',upload_id): raise web.HTTPBadRequest()
        fields=('total_ms','before_request_ms','send_ms','wait_response_ms','file_bytes','sent_body_bytes')
        cleaned={}
        for key in fields:
            value=data.get(key)
            if value is not None:
                if type(value) not in (int,float) or not math.isfinite(value) or not 0<=value<=1e12: raise web.HTTPBadRequest()
                cleaned[key]=value
        if data.get('transport') in ('fetch','xhr'): cleaned['transport']=data['transport']
        page=data.get('page_id')
        if page is not None and (not isinstance(page,str) or not re.fullmatch('[a-zA-Z0-9_-]{1,80}',page)): raise web.HTTPBadRequest()
        row=next((r for r in self.completed if r['upload_id']==upload_id and r['authenticated_user_id']==request['user_id']),None)
        if row is None:
            rows,_=await asyncio.to_thread(self.store.query,time.time()-3600,time.time(),request['user_id'],self.port)
            row=next((r for r in rows if r['upload_id']==upload_id),None)
            if row is None: raise web.HTTPNotFound()
            self.completed.append(row)
        if row.get('client') is None:
            row['client']=cleaned
            row['page_id']=page
            row['page_identity_source']='client_reported' if page else None
            row['diagnostics']=diagnose(row,self.config)
        return web.json_response({'ok':True})

    def install(self, app):
        app.middlewares.append(self.middleware())
        app.on_startup.append(self.start)
        app.on_cleanup.append(self.stop)
        app.on_response_prepare.append(self.prepared)
        app.router.add_get('/am/uploads',self.query)
        app.router.add_post('/am/uploads/client',self.client)


def percentile(values, q):
    values=sorted(v for v in values if v is not None)
    return values[max(0,math.ceil(len(values)*q)-1)] if values else None


def report(rows,start,end):
    active=[r for r in rows if r['stage'] in ('receiving','processing')]
    done=[r for r in rows if r['success'] is not None]
    users=[]
    for uid in {r['authenticated_user_id'] for r in rows}:
        own=[r for r in rows if r['authenticated_user_id']==uid]
        finished=[r for r in own if r['success'] is not None]
        live=[r for r in active if r['authenticated_user_id']==uid]
        speeds=[r['file_average_bps'] for r in finished if r['success']]
        users.append({'user_id':uid,'username':own[0]['authenticated_username'],
            'files':sum(r.get('file_count') or 0 for r in finished if r['success']),
            'bytes':sum(r.get('file_bytes') or 0 for r in finished if r['success']),
            'current_uploads':len(live),'current_bps':sum(r.get('body_rate_5s') or 0 for r in live),
            'p50_bps':percentile(speeds,.5),'p10_bps':percentile(speeds,.1),
            'average_seconds':sum(r['duration_seconds'] for r in finished)/len(finished) if finished else None,
            'failure_ratio':sum(not r['success'] for r in finished)/len(finished) if finished else None,
            'slow_ratio':sum(r['slow'] for r in finished)/len(finished) if finished else None,
            'last_at':max(r['started_at'] for r in own),
            'last_bps':max(own,key=lambda r:r['started_at']).get('file_average_bps')})
    buckets={}
    # Throughput from byte deltas assigned to their sampled time interval, not
    # from a sum/mean of concurrent per-file average rates.
    grain=max(60, math.ceil((end-start)/240/60)*60)
    for r in rows:
        previous=(0,0)
        for point in r.get('curve',[]):
            elapsed,body=point[:2]
            left=r['started_at']+previous[0]; right=r['started_at']+elapsed
            delta=body-previous[1]
            if right>left:
                t=max(start,left)
                while t<min(end,right):
                    key=int(t//grain)*grain
                    stop=min(right,end,key+grain)
                    bucket=buckets.setdefault(key,{'at':key,'bytes':0,'ports':{}})
                    amount=delta*(stop-t)/(right-left)
                    bucket['bytes']+=amount
                    port=str(r['instance_port']); bucket['ports'][port]=bucket['ports'].get(port,0)+amount
                    t=stop
            previous=(elapsed,body)
    for b in buckets.values():
        width=min(end,b['at']+grain)-max(start,b['at'])
        b['bps']=b['bytes']/width if width>0 else None
        b['port_bps']={p:v/width for p,v in b['ports'].items()} if width>0 else {}
    for row in rows:
        key=int(row['started_at']//grain)*grain
        bucket=buckets.setdefault(key,{'at':key,'bytes':None,'bps':None,'port_bps':{}})
        bucket.setdefault('durations',[])
        for name in ('successes','failures','slow_count'): bucket.setdefault(name,0)
        if row['success'] is not None:
            bucket['successes']+=int(row['success'])
            bucket['failures']+=int(not row['success'])
            bucket['durations'].append(row['duration_seconds'])
        bucket['slow_count']+=int(row['slow'])
    for bucket in buckets.values():
        durations=bucket.pop('durations',[])
        bucket['duration_p50']=percentile(durations,.5)
        bucket['duration_p95']=percentile(durations,.95)
        events=[]
        for row in rows:
            left=max(row['started_at'],bucket['at'])
            right=min(row.get('handler_completed_at') or end,bucket['at']+grain)
            if right>left: events.extend(((left,1),(right,-1)))
        concurrent=peak=0
        for _,delta in sorted(events):
            concurrent+=delta;peak=max(peak,concurrent)
        bucket['concurrent_requests']=peak
        total=bucket.get('successes',0)+bucket.get('failures',0)
        bucket['failure_ratio']=bucket.get('failures',0)/total if total else None
    today=math.floor((time.time()+8*3600)/86400)*86400-8*3600
    recent=[r for r in done if r['started_at']>=time.time()-3600]
    recent_files=[r for r in recent if r['success'] and r.get('file_receive_seconds') and r.get('file_bytes') is not None]
    receive_seconds=sum(r['file_receive_seconds'] for r in recent_files)
    return {'active':active,'users':sorted(users,key=lambda r:r['bytes'],reverse=True),
        'overview':{'active_users':len({r['authenticated_user_id'] for r in active}),
            'active_requests':len(active),'active_files':sum(r.get('file_count') or 0 for r in active),
            'current_body_bps':sum(r.get('body_rate_5s') or 0 for r in active),
            'today_files':sum(r.get('file_count') or 0 for r in done if r['success'] and r['started_at']>=today),
            'today_bytes':sum(r.get('file_bytes') or 0 for r in done if r['success'] and r['started_at']>=today),
            'hour_slow':sum(r['slow'] for r in recent),'hour_failed':sum(not r['success'] for r in recent),
            'hour_p50_file_bps':percentile([r['file_average_bps'] for r in recent if r['success']],.5),
            'hour_weighted_file_bps':sum(r['file_bytes'] for r in recent_files)/receive_seconds if receive_seconds else None,
            'stalled':sum(r['stalled'] for r in active),
            'duration_p50':percentile([r['duration_seconds'] for r in done],.5),
            'duration_p95':percentile([r['duration_seconds'] for r in done],.95)},
        'trend':sorted(buckets.values(),key=lambda r:r['at']),
        'note':'吞吐按曲线字节增量与时间桶重叠估计；无曲线为未知。统计只包含当前筛选范围，最多2000条，partial=true时不代表全量。'}
