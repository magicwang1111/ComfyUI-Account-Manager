"""CPU-only ComfyUI in a per-employee filesystem. Transport is a private Unix socket."""
import asyncio
import io
import os
from pathlib import Path
import secrets
import uuid
import socket
import struct
import subprocess
import warnings

from aiohttp import web
from PIL import Image, ImageOps

ALLOWED = frozenset(('EmptyImage','ImagePass','PreviewImage','SaveImage','LoadImage',
                     'ImageScale','ImageInvert','ImageCrop','ImageFlip','ImageRotate'))
LIMIT = 4 * 1024 * 1024
PIXELS = 2048 * 2048


class ImagePass:
    """Compatible pass-through without importing unrelated third-party nodes."""
    CATEGORY = 'image'
    FUNCTION = 'run'
    RETURN_TYPES = ('IMAGE',)

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {'image': ('IMAGE',)}}

    def run(self, image):
        return (image,)


def normalize(data, directory):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=['PNG','JPEG','WEBP']) as src:
                if (max(src.size) > 2048 or src.width * src.height > PIXELS or
                        getattr(src, 'n_frames', 1) != 1):
                    raise ValueError
                src.load()
                image = ImageOps.exif_transpose(src).convert('RGBA')
                image.info.clear()
    except (OSError, SyntaxError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise web.HTTPBadRequest(text='Invalid or oversized image') from None
    name = secrets.token_hex(16) + '.png'
    target = directory / name
    with target.open('xb') as stream:
        try:
            image.save(stream, 'PNG')
        except Exception:
            target.unlink(missing_ok=True)
            raise
    return name


def history_status(item):
    # PromptQueue.get_history applies this under its lock. No deepcopy of graphs,
    # outputs, arbitrary node results, exception text or client metadata.
    info = item.get('status') or {}
    status = {'success':'completed','error':'failed'}.get(info.get('status_str'))
    start = end = error = None
    for message in info.get('messages', ()):
        if not isinstance(message,(tuple,list)) or len(message)!=2 or not isinstance(message[1],dict):
            continue
        event, data = message
        at = data.get('timestamp')
        if event=='execution_interrupted':
            status='cancelled'
        elif event=='execution_error':
            error=data
        if type(at) is int and 0 < at < 253402128000000:
            if event=='execution_start':
                start=at
            elif event in ('execution_success','execution_error','execution_interrupted'):
                end=at
    result = dict(status=status, start_ms=start, end_ms=end)
    if status == 'failed' and error is not None:
        import re
        node = error.get('node_id')
        if type(node) is int and 0 <= node <= 99999999:
            node = str(node)
        if type(node) is str and re.fullmatch(r'[0-9]{1,8}(?::[0-9]{1,8}){0,5}', node):
            result['node_id'] = node
        kind = error.get('node_type')
        if type(kind) is str and len(kind) <= 96:
            # Isolated pilot workers may not have the business plugin table.
            if __package__:
                from .business_nodes import PROVIDERS
            else:
                import sys
                PROVIDERS = getattr(sys.modules.get('business_nodes'), 'PROVIDERS', {})
            if kind in ALLOWED or kind in PROVIDERS:
                result['node_type'] = kind
        text = error.get('exception_message')
        if type(text) is str:
            codes = re.findall(r'\[AM114:([a-z]{1,16})\]', text[:512])
            if len(codes) == 1 and codes[0] in (
                    'dns', 'tls', 'network', 'timeout', 'auth', 'permission', 'quota', 'rate',
                    'request', 'media', 'response', 'result', 'upload', 'setup', 'editduration', 'arkratio', 'arkmode', 'arkface', 'arkreview', 'arkasset', 'arklimit', 'arkformat', 'arkparam', 'arkref', 'arkcreate', 'arkpoll', 'imm', 'ims', 'history', 'segments', 'merge', 'noaudio', 'reference', 'capability', 'unknown',
                    'wantotal', 'refvideo', 'refaudio', 'refimages', 'promptlimit', 'happyedit', 'wanmissing', 'wanres', 'tensorlimit', 'localmedia', 'localparam', 'localfile', 'localerror', 'persist', 'unconfirmed', 'received',
                    'klingrefs', 'klingframe', 'klingprompt', 'seededit', 'imagecount', 'agentprompt', 'asraudio'):
                result['error_code'] = codes[0]
                info = error.get('am114_details')
                if type(info) is dict and codes[0] in ('tensorlimit','wantotal','refvideo','refaudio','refimages','promptlimit'):
                    keys = ('actual','limit','output') if codes[0]=='wantotal' else ('actual','limit')
                    if codes[0]=='tensorlimit' and 'count' in info:
                        keys += ('count', 'width', 'height', 'channels')
                    if all(type(info.get(k)) is int and 0<=info[k]<=100000000 for k in keys):
                        result['details'] = {k:info[k] for k in keys}
    return result


def job_status(queue, prompt_id):
    try:
        if str(uuid.UUID(prompt_id))!=prompt_id:
            raise ValueError
    except ValueError:
        raise web.HTTPBadRequest() from None
    running, queued = queue.get_current_queue_volatile()
    terminal = queue.get_history(prompt_id=prompt_id, map_function=history_status).get(prompt_id)
    if terminal:
        return dict(id=prompt_id, **terminal)
    for state, items in (('running',running),('queued',queued)):
        if any(item[1]==prompt_id for item in items):
            generation = getattr(queue, 'waiting_rounds', {}).get(prompt_id)
            if generation:
                return dict(id=prompt_id, status='waiting', wait_round=generation)
            return dict(id=prompt_id,status=state)
    return dict(id=prompt_id,status='missing')


def guard(uid, directory, queue, media=None, workspace=None):
    submissions = asyncio.Lock()
    uploads = asyncio.Semaphore(2)

    @web.middleware
    async def check(request, handler):
        sock = request.transport.get_extra_info('socket')
        if (sock.family != socket.AF_UNIX or
                struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1] != uid
                or 'Authorization' in request.headers or 'Cookie' in request.headers):
            raise web.HTTPForbidden()
        if request.method=='GET' and request.path.startswith('/am114/job/'):
            return web.json_response(job_status(queue,request.path.removeprefix('/am114/job/')))
        if workspace is not None:
            keys = request.headers.getall('X-AM-Workspace', [])
            if not keys and request.method == 'GET' and request.path == '/api/prompt':
                return await handler(request)  # local drain/health query
            if len(keys) != 1:
                raise web.HTTPForbidden()
            try:
                scope = workspace.context(keys[0])
                with scope:
                    import folder_paths
                    return await handle(request, handler, Path(folder_paths.get_input_directory()))
            except PermissionError:
                raise web.HTTPForbidden() from None
        return await handle(request, handler, directory)

    async def handle(request, handler, directory):
        if media and request.method in ('GET','HEAD') and request.path in (
                '/api/view','/api/vhs/viewaudio','/api/vhs/viewvideo','/api/vhs/queryvideo','/api/viewvideo','/internal/files/input'):
            import folder_paths
            dirs = dict(input=directory,output=Path(folder_paths.get_output_directory()),temp=Path(folder_paths.get_temp_directory()))
            return await media.view(request,dirs)
        if media and request.method=='POST' and request.path in ('/api/upload/image','/api/upload/video','/api/upload/audio','/api/upload/mask'):
            async with uploads:
                return await media.upload(request,directory)
        if request.method == 'POST' and request.path.removeprefix('/api').startswith('/upload/'):
            if (request.path != '/api/upload/image' or request.content_type != 'multipart/form-data'
                    or 'Content-Encoding' in request.headers):
                raise web.HTTPForbidden()
            if not request.content_length or request.content_length > LIMIT + 16384:
                raise web.HTTPRequestEntityTooLarge(max_size=LIMIT, actual_size=request.content_length or 0)
            async with uploads:
                try:
                    form = await request.multipart()
                    part = await form.next()
                    if part is None or part.name != 'image' or not part.filename:
                        raise web.HTTPBadRequest()
                    data = await part.read(decode=False)
                    if await form.next() is not None:
                        raise web.HTTPBadRequest()
                except (ValueError, AssertionError, AttributeError):
                    raise web.HTTPBadRequest() from None
                if len(data) > LIMIT:
                    raise web.HTTPRequestEntityTooLarge(max_size=LIMIT, actual_size=len(data))
                name = await asyncio.to_thread(normalize, data, directory)
                return web.json_response(dict(name=name, type='input', subfolder=''))
        if request.method == 'POST' and request.path in ('/api/prompt','/prompt'):
            async with submissions:
                if queue.get_tasks_remaining() >= 8 or (workspace and queue.global_tasks_remaining() >= 32):
                    raise web.HTTPTooManyRequests(text='Queue full')
                return await handler(request)
        return await handler(request)

    return check


def main():
    state = Path(os.environ['STATE_DIRECTORY'])
    for label in ('user','input','output'):
        (state/label).mkdir(mode=0o700, exist_ok=True)
    import main as comfy
    import nodes
    import folder_paths
    loop, server, _ = comfy.start_comfyui()
    media = None
    if os.environ.get('AM114_BUSINESS') == '1':
        import business_nodes
        business_nodes.install(nodes)
        if os.getenv('AM114_PROVIDERS'):
            import provider_client, provider_worker
            provider_worker.install(nodes.NODE_CLASS_MAPPINGS, provider_client.enabled())
        server.app.middlewares.insert(0, business_nodes.business)
        if os.environ.get('AM114_MEDIA') == '1':
            import canvas_media as media
    else:
        nodes.NODE_CLASS_MAPPINGS['ImagePass'] = ImagePass
        for key in set(nodes.NODE_CLASS_MAPPINGS) - ALLOWED:
            del nodes.NODE_CLASS_MAPPINGS[key]
    missing = ALLOWED.difference(nodes.NODE_CLASS_MAPPINGS)
    if missing:
        raise RuntimeError(f'Expected CPU nodes missing: {missing}')
    uid = int(os.environ['CANVAS_GATEWAY_UID'])
    runtime = Path(os.environ['RUNTIME_DIRECTORY'])
    endpoint = runtime/'editor.sock'
    inputs = Path(folder_paths.get_input_directory())
    workspace = None
    if os.getenv('AM114_SHARED') == '1':
        import canvas_workspace as workspace
        import canvas_events
        from comfy.cli_args import args
        if not args.cache_none or not media:
            raise RuntimeError('Shared canvas requires private media and no cross-job cache')
        workspace.install(server, state)
        canvas_events.install(server)
    server.app.middlewares.insert(0, guard(uid, inputs, server.prompt_queue, media, workspace))
    Image.MAX_IMAGE_PIXELS = PIXELS

    async def serve():
        await server.setup()
        runner = web.AppRunner(server.app, access_log=None)
        await runner.setup()
        await web.UnixSite(runner, str(endpoint)).start()
        for path, perms in ((runtime, '--x'), (endpoint, 'rw-')):
            subprocess.run(['/usr/bin/setfacl', '-m', f'u:{uid}:{perms}', str(path)], check=True)
        await server.publish_loop()

    loop.run_until_complete(serve())


if __name__ == '__main__':
    main()
