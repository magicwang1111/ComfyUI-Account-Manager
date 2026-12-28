"""HTTP boundary for ordinary direct clients, after authentication and editor checks."""
import asyncio
import math
import ipaddress
import json
import re
import sqlite3
import time
import uuid
from collections import OrderedDict
from contextlib import suppress

from aiohttp import web

from .direct_probe import ProbeUnavailable
from .direct_gate import ERRORS, UNAVAILABLE, PromptDenied

MIB = 1024**2
BODY = 16*MIB


def reject(code, delay=0, status=None, message=None):
    if status is None:
        status, message = ERRORS[code]
    headers = {'Cache-Control': 'no-store'}
    if delay:
        headers['Retry-After'] = str(delay)
    response = web.json_response(dict(success=False, error=code, message=message, retryable=bool(delay),
                                      retry_after=delay, request_id=uuid.uuid4().hex), status=status, headers=headers)
    response.force_close()
    return response


def check_body(request):
    if request.content_length is None:
        return reject('content_length_required', 0, 411, '请提供 Content-Length，直连上传不接受未知长度。')
    if request.content_length > BODY:
        return reject('request_body_too_large', 0, 413, '含表单在内的请求体不能超过 16 MiB。')
    if request.headers.get('Content-Encoding') or request.content_type != 'multipart/form-data':
        return reject('invalid_upload_form', 0, 415, '请使用未压缩的 multipart/form-data。')
    request._client_max_size = min(request.client_max_size or BODY, BODY)
    original = request.multipart

    async def multipart():
        reader = await original()
        advance = reader.next
        parts = files = 0

        async def checked():
            nonlocal parts, files
            if request.get('am_io_interrupted'):
                return None
            part = await advance()
            if part is not None:
                parts += 1
                files += int(getattr(part, 'filename', None) is not None)
                if (parts > 16 or files > 1 or not hasattr(part, 'filename') or part.headers.get('Content-Encoding')
                        or part.headers.get('Content-Transfer-Encoding', '').lower() not in ('', 'binary', '8bit', '7bit')):
                    if request.path.removeprefix('/api') == '/assets':
                        raise InvalidForm()
                    # Finish request.post() so aiohttp owns and closes earlier FileFields.
                    request['am_invalid_form'] = True
                    return None
                if not part.filename:
                    return part
                read = part.read_chunk

                async def read_chunk(*args, **kwargs):
                    chunk = await read(*args, **kwargs)
                    if stop := request['am_resource_gate'].transfer_stop():
                        if request.path.removeprefix('/api') == '/assets':
                            raise PressureChanged(stop)
                        # Let aiohttp finish constructing its FileField for deterministic cleanup.
                        request['am_io_interrupted'] = stop
                        return b''
                    return chunk
                part.read_chunk = read_chunk
            return part
        reader.next = checked
        return reader
    request.multipart = multipart


class PressureChanged(Exception):
    pass


def recheck(request):
    try:
        code = request['am_resource_gate'].recheck(request['user_id'])
    except (OSError, sqlite3.Error, ValueError, KeyError):
        code = UNAVAILABLE
    if code:
        raise PressureChanged(code)


class InvalidForm(Exception):
    pass


class PacedWriter:
    """Preserve aiohttp framing and Range handling, pacing before every socket write."""
    def __init__(self, writer, rate, gate, key):
        self.key = key
        self.renew_at = time.monotonic()+45
        self.writer, self.rate, self.gate = writer, rate, gate
        self.size = 0

    def __getattr__(self, name):
        return getattr(self.writer, name)

    @property
    def length(self):
        return self.writer.length

    @length.setter
    def length(self, value):
        self.writer.length = value

    async def write(self, data, **kwargs):
        for i in range(0, len(data), 65536):
            chunk = data[i:i+65536]
            if time.monotonic() >= self.renew_at:
                if not await asyncio.to_thread(self.gate.renew, self.key):
                    raise ConnectionResetError('download reservation expired')
                self.renew_at = time.monotonic()+45
            m = self.gate.metrics
            priority = not m or m.get('queued', 0) >= self.gate.config['queued']
            factor = 8 if priority or self.gate.blocked or self.gate.emergency() else 1
            await asyncio.sleep(factor*len(chunk)/self.rate)
            # Headers may already be on the wire. Pause at the chunk boundary instead
            # of appending an error document to a partially downloaded media file.
            while self.gate.transfer_stop():
                if time.monotonic() >= self.renew_at:
                    if not await asyncio.to_thread(self.gate.renew, self.key):
                        raise ConnectionResetError('download reservation expired')
                    self.renew_at = time.monotonic()+45
                await asyncio.sleep(.5)
            await asyncio.wait_for(self.writer.write(chunk, **kwargs), 60)
            self.size += len(chunk)

    async def write_eof(self, data=b''):
        if data:
            await self.write(data)
        await self.writer.write_eof()


async def send_file(response, request, file, offset, count):
    writer = await web.StreamResponse.prepare(response, request)
    return await response._sendfile_fallback(writer, file, offset, count)


def prompt_info(request):
    # Prefer the source resolved by authenticated ingress, never raw forwarding headers.
    peer = request.transport.get_extra_info('peername') if request.transport else None
    address = None
    if isinstance(peer, tuple) and peer:
        with suppress(ValueError):
            address = str(ipaddress.ip_address(peer[0]))
    ua = request.headers.get('User-Agent', '')[:256].lower()
    client = next((tag for tag in ('python-requests', 'httpx', 'aiohttp', 'curl', 'node', 'go-http-client',
                                    'postman', 'mozilla') if tag in ua), 'other' if ua else 'unknown')
    return dict(peer=request.get('security', {}).get('ip', address), client=client, bytes=request.content_length)


def request_info(request, gate):
    # Store only fixed route names. Never retain query strings, filenames or IDs.
    path = request.path.removeprefix('/api')
    for prefix in ('/jobs/', '/assets/', '/history/', '/llm/agent-tasks/', '/account_manager/delivery-retry/'):
        if path.startswith(prefix):
            path = prefix + '*' + ('/files/*' if '/files/' in path else '/recover' if path.endswith('/recover') else '')
            break
    auth = 'Bearer' if request.headers.get('Authorization','').startswith('Bearer ') else '会话'
    return dict(port=gate.port,route=request.method+' '+path[:80],source='直连判定 · '+auth,
                binding=request.get('am_binding','无网页上传授权'))


class DirectHTTP:
    def __init__(self, gate):
        self.gate = gate
        self.cache = OrderedDict()

    def observe(self,request,channel,kind,prompt=None):
        self.gate.sources.observe(self.gate.clock(),request['user_id'],channel,kind,prompt)

    async def prompt(self, request, handler, admin):
        started = time.monotonic()
        response = None
        self.observe(request, 'api', 'prompt')
        try:
            response = await handler(request) if admin else await self.run(request, handler, 'prompt')
            return response
        finally:
            # Admission denials already have a minute aggregate. Never write per cache hit.
            if admin or request.get('am_direct'):
                with suppress(Exception):
                    data = {}
                    if isinstance(response, web.Response) and response.body:
                        with suppress(ValueError, TypeError):
                            data = json.loads(response.body)
                    error = data.get('error')
                    if isinstance(error, dict):
                        error = error.get('type')
                    code = error if isinstance(error,str) and re.fullmatch('[a-z_]{1,64}', error) else None
                    entry = dict(prompt_info(request), port=self.gate.port, nodes=request.get('am_node_count'),
                                 status=response.status if response is not None else 500, code=code,
                                 prompt_id=data.get('prompt_id'), ms=round((time.monotonic()-started)*1000))
                    await asyncio.to_thread(self.gate.audit_prompt,request['user_id'],entry)

    async def web_upload(self, request, handler):
        self.observe(request,'web','upload')
        try:
            key = await asyncio.to_thread(self.gate.web, request['user_id'])
        except (OSError, sqlite3.Error):
            return await handler(request)
        if isinstance(key,int):
            return reject('web_account_upload_limited',key,429,'该账号已达到管理员单独设置的网页上传频率上限，请稍后重试。')
        try:
            return await handler(request)
        finally:
            with suppress(OSError, sqlite3.Error):
                await asyncio.to_thread(self.gate.finish, key, 0)

    async def read(self, request, handler, editor, is_admin):
        path = request.path.removeprefix('/api')
        if path in ('/viewvideo','/vhs/viewvideo','/vhs/viewaudio','/vhs/queryvideo'):
            kind = 'preview'
        elif (path.startswith('/llm/agent-tasks/') and '/files/' in path) or path == '/view' or (path.startswith('/assets/') and path.endswith('/content')):
            kind = 'download'
        elif path in ('/history','/assets','/jobs','/queue','/tags','/llm/agent-tasks'):
            kind = 'history'
        elif path.startswith(('/jobs/', '/history/', '/assets/', '/llm/agent-tasks/')) or path in ('/prompt', '/am/uploads/limits', '/am/access'):
            kind = 'poll'
        else:
            return await handler(request)
        if editor:
            self.observe(request,'web',kind)
        if editor and kind in ('poll','history'):
            self.gate.web_activity.add(self.gate.clock(),request['user_id'])
        if editor:
            return await handler(request)
        self.observe_unbound(request,kind)
        if await asyncio.to_thread(is_admin, request['user_id']):
            return await handler(request)
        if path == '/llm/agent-tasks' and request.query.get('summary') != '1':
            return reject('invalid_pagination', 0, 400, '直连查询 Agent 任务请指定 summary=1，按 next 游标翻页。')
        if path in ('/jobs', '/history', '/assets'):
            field = 'max_items' if path == '/history' else 'limit'
            try:
                if (len(request.query.getall(field, [])) > 1 or not 1 <= int(request.query.get(field, 0)) <= 20
                        or not 0 <= int(request.query.get('offset', 0)) <= 1000):
                    raise ValueError()
            except ValueError:
                return reject('invalid_pagination', 0, 400, f'请指定 {field}=1 至 20，offset 为 0 至 1000。')
        if kind == 'preview' or (path == '/view' and ('preview' in request.query or request.query.get('channel', 'rgba') != 'rgba')):
            return reject('api_preview_disabled', 0, 400, '直连仅支持下载原文件，请在客户端生成预览。')
        return await self.run(request, handler, kind)

    def observe_unbound(self,request,kind):
        # A stale page cookie cannot establish either the application or the operator.
        explicit = request.headers.get('Authorization','').startswith('Bearer ')
        request['am_source']='api' if explicit and not request.get('am_stale_editor') else 'unknown'
        self.observe(request,request['am_source'],kind)

    async def run(self, request, handler, kind='upload'):
        if kind in ('task','upload'):
            self.observe_unbound(request,kind)
        user = request['user_id']
        if kind == 'upload':
            invalid = check_body(request)
            if invalid is not None:
                return invalid
        cached = self.cache.get((user,kind))
        now = time.monotonic()
        if cached and now < cached[0]:
            return reject(cached[1], max(0, math.ceil(cached[2]-now)))
        try:
            context = request_info(request,self.gate)
            if kind == 'prompt':
                context.update(prompt_info(request))
            result = await asyncio.to_thread(self.gate.admit, user, kind, context)
        except (OSError, sqlite3.Error, ValueError, KeyError):
            result = dict(error=UNAVAILABLE, delay=30)
        if 'error' in result:
            delay, code = result['delay'], result['error']
            self.cache[user,kind] = now+.75, code, now+delay
            if len(self.cache) > 2048:
                self.cache.popitem(last=False)
            return reject(code, delay)
        request['am_direct'] = c = result['config']
        size = 0
        try:
            if kind == 'upload':
                request['am_resource_gate'] = self.gate
                request['am_media_limits'] = {**c['limits'], 'pixels': c['pixels']*1000000}
                try:
                    async with asyncio.timeout(120):
                        response = await handler(request)
                except web.HTTPRequestEntityTooLarge:
                    return reject('request_body_too_large', 0, 413, '请求体超过服务端上限。')
                except PressureChanged as exc:
                    with suppress(OSError,sqlite3.Error,ValueError):
                        await asyncio.to_thread(self.gate.interrupted,user,str(exc),context)
                    return reject(str(exc), 120 if str(exc) not in ('api_user_disabled','api_globally_disabled','api_permission_denied') else 0)
                except ProbeUnavailable:
                    return reject('api_probe_unavailable', 60, 503, '素材隔离检查服务不可用，请稍后重试。')
                except InvalidForm:
                    return reject('invalid_upload_form', 0, 422, '每次只能上传一个文件，不支持嵌套表单和额外编码。')
                except TimeoutError:
                    return reject('upload_timeout', 0, 408, '上传超时，请先核对文件是否已保存。')
                size = request.content_length
                return response
            if kind == 'prompt':
                try:
                    return await handler(request)
                except PromptDenied as exc:
                    code = str(exc)
                    delay = 0 if ERRORS[code][0] == 403 else 30
                    with suppress(OSError, sqlite3.Error, ValueError):
                        await asyncio.to_thread(self.gate.interrupted, user, code, context, 'prompt')
                    return reject(code, delay)
            if kind != 'download':
                return await handler(request)
            # Equal shares bound aggregate bandwidth even across independent ports.
            rate = MIB*min(c['speed']/c['user_downloads'], c['total_speed']/c['downloads'])
            writer = PacedWriter(request._payload_writer, rate, self.gate, result['key'])
            request._payload_writer = writer
            try:
                async with asyncio.timeout(3600):
                    response = await handler(request)
                    if isinstance(response, web.FileResponse) and not response.prepared:
                        response._sendfile = send_file.__get__(response)
                    if not response.prepared:
                        await response.prepare(request)
                    # FileResponse.prepare reopens the file even when already sent.
                    if isinstance(response, web.FileResponse):
                        response.prepare = web.StreamResponse.prepare.__get__(response)
                    await response.write_eof()
                    return response
            except TimeoutError:
                if request.transport:
                    request.transport.close()
                raise
            finally:
                size = writer.size
        finally:
            with suppress(OSError, sqlite3.Error):
                await asyncio.to_thread(self.gate.finish, result['key'], size)
