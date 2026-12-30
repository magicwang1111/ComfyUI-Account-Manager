"""Staff media proxy. Only the already assigned worker sees the uploaded bytes."""
import asyncio
from collections import OrderedDict
from urllib.parse import parse_qsl
import json
import re
import aiohttp
from aiohttp import web

MAX_REQUEST = (256 << 20) + 16384
UPLOADS = {'/api/upload/image', '/api/upload/video', '/api/upload/audio'}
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
    if path in UPLOADS and request.method == 'POST' and policy.get('web_upload'):
        if (request.content_type != 'multipart/form-data' or 'Content-Encoding' in request.headers
                or not request.content_length or len(request.headers.getall('Content-Type', [])) != 1):
            raise web.HTTPBadRequest()
        if request.content_length > MAX_REQUEST:
            raise web.HTTPRequestEntityTooLarge(max_size=MAX_REQUEST, actual_size=request.content_length)
        headers.update({'Content-Length':str(request.content_length), 'Content-Type':request.headers['Content-Type']})
        opts['data'] = request.content.iter_chunked(128 << 10)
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
                               timeout=aiohttp.ClientTimeout(total=420,connect=8,sock_read=320)) as response:
        if response.status not in (200,206):
            status = response.status if response.status in (400,403,404,413,415,416,429,503,504) else 502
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
                return web.json_response(json.loads(await response.read()))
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
            async for block in response.content.iter_chunked(128<<10):
                await out.write(block)
        await out.write_eof()
        return out


# Old pool workers published only the plugin widget URL. Derive local file
# metadata without requesting that URL or exposing another workspace's files.
_JOB = re.compile(r'[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}')
_summaries = OrderedDict()


def video_files(job, output):
    if not isinstance(job, str) or not _JOB.fullmatch(job) or not isinstance(output, dict):
        return []
    links = output.get('video_url')
    if not isinstance(links, list) or not isinstance(output.get('video', []), list):
        return []
    files = []
    for link in links:
        if not isinstance(link, str) or not link.startswith('/api/view?') or len(link) > 1024:
            continue
        try:
            pairs = parse_qsl(link[10:], strict_parsing=True, max_num_fields=3)
        except ValueError:
            continue
        file = dict(pairs)
        if (file.get('type') == 'output' and
                re.fullmatch(job.replace('-', '') + '/video_[a-zA-Z0-9_-]+', file.get('subfolder', '')) and
                re.fullmatch(r'[a-zA-Z0-9_-]+[.](?:mp4|mov|webm|mkv)', file.get('filename', ''))):
            videos = output.setdefault('video', [])
            if file not in videos:
                videos.append(file)
            files.append(file)
    return files


def project_job(job):
    outputs = job.get('outputs')
    if not isinstance(outputs, dict):
        return {}
    videos = [dict(file, nodeId=node, mediaType='video') for node, output in outputs.items()
              for file in video_files(job.get('id'), output)]
    if not videos:
        return {}
    # Keep input previews on the canvas, but exclude them from generated assets.
    count = previewable = 0
    for output in outputs.values():
        if not isinstance(output, dict):
            continue
        for kind, values in output.items():
            if kind not in ('images', 'video', 'audio', 'gifs', '3d', 'files') or not isinstance(values, list):
                continue
            values[:] = [v for v in values if not isinstance(v, dict) or v.get('type') != 'input']
            n = sum(isinstance(v, dict) and 'filename' in v for v in values)
            count += n
            if kind != 'files':
                previewable += n
    summary = dict(outputs_count=count, previewable_outputs_count=previewable)
    if (job.get('preview_output') or {}).get('type') != 'output':
        summary['preview_output'] = videos[-1]
    job.update(summary)
    return summary


async def project_results(session, workspace, path, data):
    if not isinstance(data, dict):
        return
    if path.startswith('/api/history'):
        for job, record in data.items():
            outputs = record.get('outputs') if isinstance(record, dict) else None
            if isinstance(outputs, dict):
                for output in outputs.values():
                    video_files(job, output)
        return
    if path != '/api/jobs':
        project_job(data)
        return
    # Lists omit outputs. Consult only this workspace's completed job details,
    # caching bounded metadata, never the workflow or the original response.
    deadline = asyncio.get_running_loop().time() + 2
    for item in data.get('jobs', []):
        job = item.get('id')
        preview = item.get('preview_output') or {}
        if (item.get('status') != 'completed' or not isinstance(job, str) or not _JOB.fullmatch(job)
                or (preview.get('type') == 'output' and preview.get('mediaType') != 'video')):
            continue
        key = (workspace, job, item.get('execution_end_time'))
        if key not in _summaries:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                continue
            try:
                async with session.get('http://localhost/api/jobs/' + job, allow_redirects=False,
                                       timeout=aiohttp.ClientTimeout(total=remaining)) as response:
                    if response.status != 200:
                        continue
                    detail = await response.json()
                if not isinstance(detail, dict) or detail.get('id') != job:
                    continue
                _summaries[key] = project_job(detail)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError):
                break
            if len(_summaries) > 1024:
                _summaries.popitem(last=False)
        item.update(_summaries[key])
