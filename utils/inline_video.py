"""Reject oversized inline video before scheduling, without reading media contents."""
import asyncio
from pathlib import Path

from aiohttp import web

# Local ceiling for the encoded video alone. Recent successes used up to 22.01 MiB
# raw, while 23.12 MiB raw and above triggered provider body-buffer failures.
MAX_BASE64 = 30 * 1024**2


def oversized_input(graph, get_directory):
    root = Path(get_directory()).resolve()
    for node_id, node in graph.items():
        if not isinstance(node, dict) or node.get('class_type') != 'ComfyUI-LLM Gemini':
            continue
        inputs = node.get('inputs')
        link = inputs.get('video') if isinstance(inputs, dict) else None
        if not isinstance(link, list) or len(link) != 2 or link[1] != 0:
            continue
        source = graph.get(str(link[0]))
        if not isinstance(source, dict) or source.get('class_type') != 'LoadVideo':
            continue
        fields = source.get('inputs')
        name = fields.get('file') if isinstance(fields, dict) else None
        if not isinstance(name, str) or not name.lower().removesuffix(' [input]').endswith('.mp4'):
            continue
        relative = Path(name.removesuffix(' [input]'))
        if relative.is_absolute() or '..' in relative.parts:
            continue
        try:
            path = (root / relative).resolve(strict=True)
            if not path.is_relative_to(root) or not path.is_file():
                continue
            size = path.stat().st_size
        except (OSError, ValueError, RuntimeError):
            continue  # Leave missing or unsupported files to normal ComfyUI validation.
        if 4 * ((size + 2) // 3) > MAX_BASE64:
            return node_id, size
    return None


def inline_video_guard(get_directory, is_admin_user):
    @web.middleware
    async def guard(request, handler):
        if (request.method == 'POST' and request.path in ('/prompt', '/api/prompt')
                and request.get('user_id') and b'ComfyUI-LLM Gemini' in await request.read()):
            try:
                payload = await request.json()
            except (UnicodeError, ValueError):
                return await handler(request)
            graph = payload.get('prompt') if isinstance(payload, dict) else None
            if isinstance(graph, dict):
                hit = await asyncio.to_thread(oversized_input, graph, get_directory)
                if hit and not await asyncio.to_thread(is_admin_user, request['user_id']):
                    node_id, size = hit
                    return web.json_response({'error': {
                        'type': 'inline_video_too_large',
                        'message': 'Gemini inline video exceeds the local request budget.',
                        'details': 'Compress the input MP4 locally to 10 MiB or less before retrying.',
                        'extra_info': {'node_id': node_id, 'input_bytes': size,
                                       'max_base64_bytes': MAX_BASE64, 'queued': False},
                    }, 'node_errors': {}}, status=413)
        return await handler(request)
    return guard
