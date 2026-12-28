"""Admission checks only. Use existing temporary files, never transcode or persist metadata."""
import asyncio
from functools import lru_cache, wraps
from pathlib import Path

import av
from aiohttp import web
from PIL import Image, UnidentifiedImageError

FIELDS = {'LoadVideo': 'file', 'VHS_LoadVideo': 'video', 'VHS_LoadVideoFFmpeg': 'video'}
SUFFIXES = {'.mp4', '.mov', '.m4v', '.webm', '.mkv', '.avi', '.mts', '.m2ts', '.flv', '.mpg',
            '.mpeg', '.ts', '.3gp', '.wmv', '.ogv', '.mxf', '.vob', '.m2v', '.h264', '.hevc'}
MAX_SIDE, MAX_FPS = 1024, 24
# Match web/video/image.mjs. Direct clients must resize before sending the file.
IMAGE_MIN, IMAGE_MAX = 256, 5760
IMAGE_FORMATS = ('PNG', 'JPEG', 'WEBP', 'BMP', 'AVIF', 'GIF')
IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.bmp', '.avif', '.gif'}
OPTIONS = {'protocol_whitelist': 'pipe', 'probesize': '1048576', 'analyzeduration': '500000',
           'format_whitelist': 'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpeg,mpegts,flv,asf,ogg,mxf,mpegvideo,h264,hevc'}


class OversizedMedia(Exception):
    def __init__(self, kind, size, limit):
        self.kind, self.size, self.limit = kind, size, limit
        super().__init__(f'{kind.capitalize()} is {size} bytes. Maximum is {limit} bytes ({limit / 1024**2:g} MB).')


def check_bytes(file, kind, limits):
    if not limits:
        return
    position = file.tell()
    try:
        size = file.seek(0, 2)
    finally:
        file.seek(position)
    if size > limits[kind]:
        raise OversizedMedia(kind, size, limits[kind])


def inspect_file(file, required=True, limits=None):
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
                if not found:
                    check_bytes(file, 'video', limits)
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


def inspect_upload(file, names, mime, media_limits):
    mime = (mime or '').lower().split(';', 1)[0].strip()
    video = mime.startswith('video/') or any(video_name(name) for name in names)
    if video:
        check_bytes(file, 'video', media_limits)
    error = inspect_file(file, video, None if video else media_limits)
    if error or video or not media_limits:
        return error

    # Probe the actual header even for generic file names. Audio and other assets
    # share this endpoint, so an unrecognized non-image is not by itself an error.
    image = (mime.startswith('image/') and mime[6:].upper() in IMAGE_FORMATS
             or any(Path(name or '').suffix.lower() in IMAGE_SUFFIXES for name in names))
    position = file.tell()
    try:
        file.seek(0)
        formats = [fmt for fmt in IMAGE_FORMATS if fmt in Image.registered_extensions().values()]
        with Image.open(file, formats=formats) as source:
            check_bytes(file, 'image', media_limits)
            if source.width*source.height > media_limits.get('pixels', IMAGE_MAX**2):
                return 'image_pixels_exceeded'
            if min(source.size) < IMAGE_MIN or max(source.size) > IMAGE_MAX:
                return 'image_limit_exceeded'
    except UnidentifiedImageError:
        if image:
            return 'invalid_image_metadata'
    except Image.DecompressionBombError:
        return 'image_limit_exceeded'
    except (OSError, ValueError, SyntaxError, OverflowError):
        return 'invalid_image_metadata'
    finally:
        file.seek(position)


def check_form(form, media_limits=False):
    for field in form.values():
        if isinstance(field, web.FileField):
            error = inspect_upload(field.file, (field.filename,), field.content_type, media_limits)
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


def requirements(reason):
    if reason in ('image_limit_exceeded', 'invalid_image_metadata'):
        return f'Expected a readable image with both dimensions between {IMAGE_MIN} and {IMAGE_MAX} pixels.'
    return f'Expected a readable video up to {MAX_SIDE} pixels and {MAX_FPS} fps.'


def denied(reason, node_id=None):
    kind = 'Image' if 'image' in reason else 'Video'
    return web.json_response({'error': {'type': reason, 'message': f'{kind} input validation failed.',
                            'details': requirements(reason),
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
                if request.get('am_direct'):
                    from .direct_http import recheck
                    from .direct_probe import probe
                    recheck(request)
                    return probe(file, (parsed.file_client_name, parsed.provided_name), parsed.provided_mime_type,
                                 request['am_media_limits'], request['am_direct'])
                return inspect_upload(file, (parsed.file_client_name, parsed.provided_name),
                                      parsed.provided_mime_type, request.get('am_media_limits'))
        try:
            # The asset parser streams to its own temporary file instead of request.post().
            limit = getattr(request, 'client_max_size', 0)
            if request.get('am_media_limits') and limit and parsed.file_written > limit:
                raise routes.UploadError(413, 'upload_too_large', f'File exceeds {limit} bytes.')
            try:
                error = await run(inspect)
            except OversizedMedia as exc:
                raise routes.UploadError(413, f'{exc.kind}_too_large', str(exc)) from exc
            if error:
                if request.get('am_direct'):
                    raise routes.UploadError(413 if error.endswith('_too_large') else 422, error, direct_message(error))
                raise routes.UploadError(422, error, requirements(error))
        except BaseException:
            routes.delete_temp_file_if_exists(parsed.tmp_path)
            raise
        return parsed

    routes.parse_multipart_upload = checked


def direct_message(error):
    return {'image_pixels_exceeded': '图片解码像素总数超过限制。', 'image_too_large': '图片文件超过大小上限。',
            'video_too_large': '视频文件超过大小上限。', 'image_limit_exceeded': '图片宽高必须在 256 至 5760 像素之间。',
            'video_limit_exceeded': '视频长边最多 1024 像素，帧率最多 24 fps。'}.get(error, '无法读取素材元数据，请检查文件格式。')


def install_video_limits(app, get_directory, is_admin, asset_routes=None, validate_upload=None):
    slots = asyncio.Semaphore(2)

    async def run(fn, *args):
        async with slots:
            return await asyncio.to_thread(fn, *args)

    if asset_routes and hasattr(asset_routes, 'parse_multipart_upload'):
        guard_assets(asset_routes, run)

    @web.middleware
    async def limit(request, handler):
        path = '/prompt' if request.get('am_prompt_checked') else request.path.removeprefix('/api')
        media_limits = request.get('am_media_limits', False)
        if (request.method not in ('POST', 'PUT')
                or (not media_limits and path not in ('/prompt', '/upload/image', '/upload/video', '/upload/mask', '/assets'))
                or not request.get('user_id') or request.get('am_trusted_service')):
            return await handler(request)
        if await asyncio.to_thread(is_admin, request['user_id']):
            return await handler(request)
        if validate_upload and path in ('/upload/image','/upload/video','/upload/mask'):
            if not await run(validate_upload,await request.post(),request['user_id'],path=='/upload/mask'):
                raise web.HTTPForbidden(reason='Invalid upload destination')
            if path=='/upload/mask':return await handler(request)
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
            if request.get('am_direct'):
                from .direct_http import recheck, reject
                from .direct_probe import probe
                form = await request.post()
                if stop := request.get('am_io_interrupted'):
                    return reject(stop, 120)
                files = [v for v in form.values() if isinstance(v, web.FileField)]
                if request.get('am_invalid_form') or len(files) != 1:
                    return reject('invalid_upload_form', 0, 422, '每次必须上传一个文件。')
                await asyncio.to_thread(recheck, request)
                field = files[0]
                error = await run(probe, field.file, (field.filename,), field.content_type, media_limits, request['am_direct'])
                if error:
                    return reject(error, 0, 413 if error.endswith('_too_large') else 422, direct_message(error))
                return await handler(request)
            # aiohttp caches post() and the native handler reuses the same FileField.
            try:
                error = await run(check_form, await request.post(), media_limits)
            except OversizedMedia as exc:
                return web.json_response({'error': {'type': f'{exc.kind}_too_large', 'message': str(exc),
                                          'extra_info': {'input_bytes': exc.size, 'max_bytes': exc.limit}}}, status=413)
            if error:
                return denied(error)
        return await handler(request)

    app.middlewares.append(limit)
