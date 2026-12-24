"""Admission checks only. Use existing temporary files, never transcode or persist metadata."""
import asyncio
from functools import lru_cache, wraps
from pathlib import Path

import av
from aiohttp import web

FIELDS = {'LoadVideo': 'file', 'VHS_LoadVideo': 'video', 'VHS_LoadVideoFFmpeg': 'video'}
SUFFIXES = {'.mp4', '.mov', '.m4v', '.webm', '.mkv', '.avi', '.mts', '.m2ts', '.flv', '.mpg',
            '.mpeg', '.ts', '.3gp', '.wmv', '.ogv', '.mxf', '.vob', '.m2v', '.h264', '.hevc'}
MAX_SIDE, MAX_FPS = 1024, 24
OPTIONS = {'protocol_whitelist': 'pipe', 'probesize': '1048576', 'analyzeduration': '500000',
           'format_whitelist': 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,asf,ogg,mxf,mpegvideo,h264,hevc'}


def inspect_file(file, required=True):
    position = file.tell()
    try:
        file.seek(0)
        head = file.read(16)
        if not required and not (head[4:8] in (b'ftyp', b'moov', b'mdat', b'wide') or head[8:12] == b'AVI '
                                 or head.startswith((b'\x1aE\xdf\xa3', b'FLV', b'\x00\x00\x01\xba'))):
            return None
        if not required and head[8:12] in (b'avif', b'avis', b'heic', b'mif1', b'heix', b'M4A '):
            return None
        file.seek(0)
        with av.open(file, mode='r', options=OPTIONS.copy()) as container:
            found = False
            for stream in container.streams.video:
                if stream.disposition & av.stream.Disposition.attached_pic:
                    continue
                found = True
                fps = stream.average_rate or stream.guessed_rate
                if not fps or fps <= 0 or min(stream.width, stream.height) <= 0:
                    return 'invalid_video_metadata'
                if max(stream.width, stream.height) > MAX_SIDE or fps > MAX_FPS:
                    return 'video_limit_exceeded'
            if required and not found:
                return 'invalid_video_metadata'
    except (av.FFmpegError, OSError, ValueError, OverflowError):
        return 'invalid_video_metadata'
    finally:
        file.seek(position)


def video_name(name):
    return Path(name or '').suffix.lower() in SUFFIXES


def check_form(form):
    for field in form.values():
        if isinstance(field, web.FileField):
            error = inspect_file(field.file, video_name(field.filename) or (field.content_type or '').lower().startswith('video/'))
            if error:
                return error


@lru_cache(maxsize=512)
def check_path(path, version):
    with path.open('rb') as file:
        return inspect_file(file)


def check_graph(graph, get_directory):
    root = None
    for node_id, node in graph.items():
        if not isinstance(node, dict) or not isinstance(node.get('inputs'), dict):
            continue
        kind = node.get('class_type')
        if not isinstance(kind, str) or kind not in FIELDS:
            continue
        value = node['inputs'].get(FIELDS[kind])
        if not isinstance(value, str):
            continue  # Computed inputs have no local file at submission time.
        try:
            root = root or Path(get_directory()).resolve()
            relative = Path(value.removesuffix(' [input]'))
            if relative.is_absolute() or '..' in relative.parts:
                return node_id, 'invalid_video_path'
            path = (root / relative).resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file():
                return node_id, 'invalid_video_path'
            stat = path.stat()
            error = check_path(path, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
            if error:
                return node_id, error
        except FileNotFoundError:
            continue  # Missing files remain subject to ComfyUI validation.
        except (OSError, ValueError, RuntimeError):
            return node_id, 'invalid_video_metadata'


def denied(reason, node_id=None):
    return web.json_response({'error': {'type': reason, 'message': 'Video input validation failed.',
                            'details': 'Expected a readable video up to 1024 pixels and 24 fps.',
                            'extra_info': {'queued': False, 'node_id': node_id}}, 'node_errors': {}}, status=422)


def guard_assets(routes, run):
    original = routes.parse_multipart_upload

    @wraps(original)
    async def checked(request, *args, **kwargs):
        parsed = await original(request, *args, **kwargs)
        if not request.get('am_check_video') or not parsed.tmp_path or not getattr(parsed, 'file_written', True):
            return parsed

        def inspect():
            with open(parsed.tmp_path, 'rb') as file:
                return inspect_file(file, video_name(parsed.file_client_name) or video_name(parsed.provided_name)
                                    or (parsed.provided_mime_type or '').startswith('video/'))
        try:
            error = await run(inspect)
            if error:
                raise routes.UploadError(422, error, 'Video input validation failed.')
        except BaseException:
            routes.delete_temp_file_if_exists(parsed.tmp_path)
            raise
        return parsed

    routes.parse_multipart_upload = checked


def install_video_limits(app, get_directory, is_admin, asset_routes=None):
    slots = asyncio.Semaphore(2)

    async def run(fn, *args):
        async with slots:
            return await asyncio.to_thread(fn, *args)

    if asset_routes and hasattr(asset_routes, 'parse_multipart_upload'):
        guard_assets(asset_routes, run)

    @web.middleware
    async def limit(request, handler):
        path = request.path.removeprefix('/api')
        if (request.method not in ('POST', 'PUT') or path not in ('/prompt', '/upload/image', '/upload/video', '/assets')
                or not request.get('user_id') or request.get('am_trusted_service')):
            return await handler(request)
        if await asyncio.to_thread(is_admin, request['user_id']):
            return await handler(request)
        if path == '/prompt':
            try:
                payload = await request.json()
            except (ValueError, UnicodeError):
                return await handler(request)
            graph = payload.get('prompt') if isinstance(payload, dict) else None
            if isinstance(graph, dict):
                hit = await run(check_graph, graph, get_directory)
                if hit:
                    return denied(hit[1], hit[0])
        elif path == '/assets':
            request['am_check_video'] = True
        elif request.content_type == 'multipart/form-data':
            # aiohttp caches post() and the native handler reuses the same FileField.
            error = await run(check_form, await request.post())
            if error:
                return denied(error)
        return await handler(request)

    app.middlewares.append(limit)
