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

from aiohttp import web, streams

from ..monitor.upload_metrics import Upload, UploadStore, client_hint, diagnose
from ..monitor.upload_storage import read_uploads, report
from .port_leases import DEFAULTS
from .port_policy import same_origin, small_json


LOG = logging.getLogger(__name__)
# Audited local ingress routes. Non-upload multipart APIs are deliberately excluded.
INGRESS = {'/upload/image', '/upload/mask', '/easyuse/upload/csv', '/assets'}


class ObservedStream:
    """Delegate each read exactly once; preserve backpressure and unread accounting."""
    # aiohttp 3.14 moved these methods onto StreamReader. Bind them to this
    # wrapper so iterating still accounts for bytes through our read methods.
    __aiter__ = streams.StreamReader.__aiter__
    iter_any = streams.StreamReader.iter_any
    iter_chunked = streams.StreamReader.iter_chunked
    iter_chunks = streams.StreamReader.iter_chunks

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
        await asyncio.to_thread(self.store.close)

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
