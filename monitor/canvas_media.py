"""Staff media proxy. Only the already assigned worker sees the uploaded bytes."""
import json
import re
import aiohttp
from aiohttp import web

MAX_FILE = 256 << 20
MAX_REQUEST = MAX_FILE + 16384
UPLOADS = {'/api/upload/image', '/api/upload/video', '/api/upload/audio','/api/upload/mask'}
VIEWS = {'/api/view', '/api/viewvideo', '/api/vhs/viewvideo', '/api/vhs/viewaudio',
         '/api/vhs/queryvideo', '/internal/files/input'}
PATHS = UPLOADS | VIEWS
JSON_ROUTES = UPLOADS | {'/api/vhs/queryvideo', '/internal/files/input'}
PARAMETERS = {'filename', 'subfolder', 'type', 'start_time', 'duration', 'force_rate',
              'skip_first_frames', 'select_every_nth', 'frame_load_cap'}
MIME = {'image/png','image/jpeg','image/webp','image/gif','image/bmp','video/mp4','video/webm',
        'video/quicktime','video/x-matroska','video/x-msvideo','audio/wav','audio/flac',
        'audio/ogg','audio/mpeg','audio/mp4','audio/aac','audio/webm'}


def supports(request):
    return request.path == '/view' or request.path in PATHS


async def forward(request, session, policy):
    path = '/api/view' if request.path == '/view' else request.path
    headers = {}
    opts = {}
    observation = None
    lease = request.get('resource_lease')
    if path=='/api/upload/mask' and ('employee_identity' not in request or not policy.get('web_view')):
        raise web.HTTPForbidden()
    if path in UPLOADS and request.method == 'POST' and policy.get('web_upload'):
        if (request.content_type != 'multipart/form-data' or 'Content-Encoding' in request.headers
                or not request.content_length or len(request.headers.getall('Content-Type', [])) != 1):
            raise web.HTTPBadRequest()
        if request.content_length > MAX_REQUEST:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_REQUEST, actual_size=request.content_length)
        headers.update({'Content-Length':str(request.content_length), 'Content-Type':request.headers['Content-Type']})
        if 'employee_identity' in request:
            headers['X-AM-Original']='1'
        stream = request.content.iter_chunked(128 << 10)
        if lease:
            grant = lease.grant
            headers['X-AM-Media-Policy'] = json.dumps(dict(grant['limits'],pixels=grant['pixels'],**grant['probe']))
            stream = lease.transfer(stream)
        observation = request.get('gateway_upload')
        opts['data'] = observation.stream(stream) if observation else stream
    elif path in VIEWS and request.method in ('GET', 'HEAD') and policy.get('web_view'):
        if any(len(request.query.getall(k, [])) > 1 for k in PARAMETERS):
            raise web.HTTPBadRequest()
        opts['params'] = {k: v for k,v in request.query.items() if k in PARAMETERS}
        if 'Range' in request.headers:
            if len(request.headers.getall('Range')) != 1 or not re.fullmatch(r'bytes=[0-9]{0,18}-[0-9]{0,18}',request.headers['Range']):
                raise web.HTTPRequestRangeNotSatisfiable()
            headers['Range'] = request.headers['Range']
    else:
        raise web.HTTPForbidden()
    async with session.request(request.method, 'http://localhost'+path, headers=headers, **opts,
                               allow_redirects=False, auto_decompress=False,
                               timeout=aiohttp.ClientTimeout(total=3600 if lease and lease.kind=='download' else 420,connect=8,sock_read=320)) as response:
        if response.status not in (200,206):
            status = response.status if response.status in (400,403,404,413,415,416,429,503,504) else 502
            if path == '/api/upload/image' and status == 400 and response.headers.get('X-AM-Image-Error') == 'dimensions':
                return web.json_response({'error':'image_dimensions'},status=400,headers={'X-AM-Image-Error':'dimensions'})
            limited = {}
            if status == 416 and re.fullmatch(r'bytes \*/[0-9]+',response.headers.get('Content-Range','')):
                limited['Content-Range'] = response.headers['Content-Range']
            return web.json_response({'error':'media_request_failed'},status=status,headers=limited)
        if path in JSON_ROUTES:
            if response.content_type != 'application/json' or (response.content_length or 0) > 2<<20:
                raise web.HTTPBadGateway()
            if request.method == 'HEAD':
                return web.Response(content_type='application/json')
            if response.content_length is None:
                raise web.HTTPBadGateway()
            try:
                data = json.loads(await response.read())
                if observation:
                    observation.accepted(response.headers.get('X-AM-File-Bytes'), data)
                return web.json_response(data)
            except (ValueError, RecursionError):
                raise web.HTTPBadGateway() from None
        if response.content_type not in MIME or response.content_length is None or 'Content-Encoding' in response.headers:
            raise web.HTTPBadGateway()
        out = web.StreamResponse(status=response.status, headers={
            'Cache-Control':'private, no-store', 'Content-Type':response.content_type,
            'X-Content-Type-Options':'nosniff', 'Content-Security-Policy':"default-src 'none'; sandbox",
            'Cross-Origin-Resource-Policy':'same-origin', 'Accept-Ranges':'bytes'})
        if re.fullmatch(r'"[a-f0-9]{64}"', response.headers.get('ETag', '')):
            out.headers['ETag'] = response.headers['ETag']
        if response.status == 206:
            interval = response.headers.get('Content-Range', '')
            if not re.fullmatch(r'bytes [0-9]+-[0-9]+/[0-9]+', interval):
                raise web.HTTPBadGateway()
            out.headers['Content-Range'] = interval
        out.content_length = response.content_length
        await out.prepare(request)
        if request.method != 'HEAD':
            stream = response.content.iter_chunked(128<<10)
            try:
                async for block in (lease.transfer(stream) if lease else stream):
                    await out.write(block)
            except Exception:
                # A partial download must be detectable by Content-Length. Never append a JSON error.
                if request.transport:
                    request.transport.abort()
                raise
        await out.write_eof()
        return out
