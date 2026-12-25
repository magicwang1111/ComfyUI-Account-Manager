"""Estimate inline request sizes before queueing, without decoding uploaded files."""
import asyncio
import json
from functools import lru_cache
from pathlib import Path

from aiohttp import web

# Match ComfyUI-LLM's default JSON body budget. Reserve space for the envelope,
# model defaults and generated text. Images may be re-encoded again at execution.
MAX_BASE64 = 16 * 1024**2 - 256 * 1024
PROVIDERS = {'ComfyUI-LLM ' + name for name in ('Gemini', 'GPT', 'Claude', 'Qwen', 'Qwen Bailian')}


def oversized_input(graph, get_directory):
    root = Path(get_directory()).resolve()
    visiting = set()

    @lru_cache(None)
    def measure(node_id):
        source = graph.get(node_id)
        fields = source.get('inputs') if isinstance(source, dict) else None
        if not isinstance(fields, dict):
            return 0, 0, 0
        kind = source.get('class_type')
        if kind in ('BatchImagesNode', 'ImageBatch'):
            visiting.add(node_id)
            try:
                raw = encoded = count = 0
                for key, child in fields.items():
                    if 'image' in key.lower():
                        size, length, items = linked(child)
                        raw += size
                        encoded += length
                        count += items
                return raw, encoded, count
            finally:
                visiting.remove(node_id)
        if kind not in ('LoadImage', 'LoadVideo'):
            return 0, 0, 0
        name = fields.get('image' if kind == 'LoadImage' else 'file')
        if not isinstance(name, str):
            return 0, 0, 0
        relative = Path(name.removesuffix(' [input]'))
        if relative.is_absolute() or '..' in relative.parts:
            return 0, 0, 0
        try:
            path = (root / relative).resolve(strict=True)
            if path.is_relative_to(root) and path.is_file():
                size = path.stat().st_size
                return size, 4 * ((size + 2) // 3), 1
        except (OSError, ValueError, RuntimeError):
            pass  # Let ComfyUI validate missing or computed inputs.
        return 0, 0, 0

    def linked(link):
        if isinstance(link, list) and len(link) == 2 and link[1] == 0:
            uid = str(link[0])
            if uid not in visiting and len(visiting) < 100:
                return measure(uid)
        return 0, 0, 0

    for node_id, node in graph.items():
        if not isinstance(node, dict) or not isinstance(node.get('class_type'), str) or node['class_type'] not in PROVIDERS:
            continue
        inputs = node.get('inputs')
        if not isinstance(inputs, dict):
            continue
        size, encoded, count = linked(inputs.get('image'))
        video, video64, videos = linked(inputs.get('video'))
        if node['class_type'] == 'ComfyUI-LLM Qwen Bailian' and video64 > 9_500_000:
            video = video64 = videos = 0  # This provider sends a storage URL for larger clips.
        if not count and not videos:
            continue
        text = sum(len(json.dumps(inputs[k], ensure_ascii=False).encode('utf-8'))
                   for k in ('system_prompt', 'user_prompt') if isinstance(inputs.get(k), str))
        budget = max(0, MAX_BASE64 - text)
        if encoded + video64 > budget:
            return {'node_id': node_id, 'provider': node['class_type'], 'input_bytes': size + video,
                    'image_count': count, 'video_count': videos, 'base64_bytes': encoded + video64,
                    'max_base64_bytes': budget, 'queued': False}
    return None


def missing_image(graph, targets, registry=None):
    """Only validate literal inputs reachable from requested output nodes."""
    empty = set()
    for uid, node in graph.items():
        if not isinstance(node, dict) or node.get('class_type') != 'LoadImage':
            continue
        inputs = node.get('inputs')
        value = inputs.get('image') if isinstance(inputs, dict) else None
        if value is None or isinstance(value, str) and value.removesuffix(' [input]').strip() in ('', '.'):
            empty.add(uid)
    if not empty:
        return None
    if registry is None:
        from nodes import NODE_CLASS_MAPPINGS as registry
    candidates = targets if isinstance(targets, list) else graph
    stack = [uid for uid in candidates if isinstance(uid, str) and isinstance(graph.get(uid), dict)
             and getattr(registry.get(str(graph[uid].get('class_type'))), 'OUTPUT_NODE', False)]
    seen = set()
    while stack:
        uid = stack.pop()
        if uid in empty:
            return uid
        if uid in seen:
            continue
        seen.add(uid)
        node = graph.get(uid)
        inputs = node.get('inputs') if isinstance(node, dict) else None
        if isinstance(inputs, dict):
            stack.extend(v[0] for v in inputs.values() if isinstance(v, list) and len(v) == 2
                         and isinstance(v[0], str) and isinstance(v[1], int))
    return None


def inline_video_guard(get_directory, is_admin_user):
    @web.middleware
    async def guard(request, handler):
        if (request.method == 'POST' and request.path in ('/prompt', '/api/prompt', '/am/api/prompt')
                and request.get('user_id')):
            raw = await request.read()
            inline = b'ComfyUI-LLM ' in raw
            if not inline and b'LoadImage' not in raw:
                return await handler(request)
            try:
                payload = await request.json()
            except (UnicodeError, ValueError):
                return await handler(request)
            graph = payload.get('prompt') if isinstance(payload, dict) else None
            if isinstance(graph, dict):
                uid = missing_image(graph, payload.get('partial_execution_targets'))
                if uid is not None:
                    error = {'type': 'missing_image', 'message': f'{uid} 号节点「加载图像」尚未选择图片，请上传或选择图片后再运行。',
                             'details': '', 'extra_info': {'node_id': uid, 'input_name': 'image', 'queued': False}}
                    return web.json_response({'error': error, 'node_errors': {uid: {
                        'class_type': 'LoadImage', 'errors': [error], 'dependent_outputs': []}}}, status=400)
                if not inline:
                    return await handler(request)
                hit = await asyncio.to_thread(oversized_input, graph, get_directory)
                if hit and not await asyncio.to_thread(is_admin_user, request['user_id']):
                    used, allowed = hit['base64_bytes'] / 1024**2, hit['max_base64_bytes'] / 1024**2
                    return web.json_response({'error': {
                        'type': 'inline_media_too_large' if hit['image_count'] else 'inline_video_too_large',
                        'message': f"{hit['provider']} 节点 {hit['node_id']} 的素材编码后预计超过请求上限。",
                        'details': f'预计 {used:.2f} MB，可用 {allowed:.2f} MB。请减少图片、压缩视频或缩短提示词后重试。',
                        'extra_info': hit,
                    }, 'node_errors': {}}, status=413)
        return await handler(request)
    return guard
