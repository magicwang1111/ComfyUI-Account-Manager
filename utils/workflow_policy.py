"""Default-deny admission for the isolated image worker profile."""
import asyncio
import json
import logging
import math
import sys
from pathlib import Path, PureWindowsPath

from aiohttp import web

LOG = logging.getLogger('ComfyUI-Account-Manager')
ROUTES = {'/prompt', '/api/prompt', '/am/api/prompt'}
# Only reviewed core classes. Custom executors need their own input contract.
CORE = frozenset('''KSampler KSamplerAdvanced CLIPTextEncode CLIPSetLastLayer
VAEDecode VAEEncode VAEEncodeForInpaint EmptyLatentImage LatentUpscale
LatentUpscaleBy LatentFromBatch RepeatLatentBatch ImageScale ImageScaleBy
ImageInvert ImageBatch ImagePadForOutpaint EmptyImage ConditioningAverage
ConditioningCombine ConditioningConcat ConditioningSetArea ConditioningSetMask
SetLatentNoiseMask LatentComposite LatentBlend LatentRotate LatentFlip LatentCrop
LoadImage LoadImageMask PreviewImage SaveImage CheckpointLoaderSimple VAELoader
LoraLoader CLIPLoader UNETLoader DualCLIPLoader'''.split())
MODELS = {
    'CheckpointLoaderSimple': ('ckpt_name',), 'VAELoader': ('vae_name',),
    'LoraLoader': ('lora_name',), 'CLIPLoader': ('clip_name',),
    'UNETLoader': ('unet_name',), 'DualCLIPLoader': ('clip_name1', 'clip_name2'),
}


class Denied(Exception):
    """Only constant policy codes may cross the HTTP or scheduler boundary."""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise Denied('ambiguous_json')
    return fields


def _finite_number(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise Denied('invalid_number')
    return value


def parse_submission(text):
    # Use the same JSON semantics as ComfyUI, excluding ambiguous representations.
    return json.loads(text, object_pairs_hook=_unique_fields, parse_constant=_finite_number,
                      parse_float=_finite_number)


def relative(value):
    if (not isinstance(value, str) or not value or len(value) > 1024
            or any(ord(c) < 32 or c in ':<>"|?*' for c in value)):
        raise Denied('invalid_path')
    parts = value.replace('\\', '/').split('/')
    if any(not part or part.endswith((' ', '.')) or PureWindowsPath(part).is_reserved()
           for part in parts):
        raise Denied('invalid_path')
    return parts


def contained(root, parts):
    # Reject redirects even within the common parent. Worker mounts are still required.
    path = Path(root)
    for part in parts:
        path /= part
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise Denied('redirected_path')
    if path.resolve() != Path(root).resolve().joinpath(*parts):
        raise Denied('redirected_path')


def check_graph(graph, core, slug, input_dir, output_dir, temp_dir, prefix):
    if not isinstance(graph, dict) or not graph:
        raise Denied('invalid_graph')
    if len(relative(slug)) != 1:
        raise Denied('invalid_owner')
    for node in graph.values():
        if not isinstance(node, dict) or not isinstance(node.get('inputs'), dict):
            raise Denied('invalid_graph')
        kind = node.get('class_type')
        if not isinstance(kind, str) or kind not in CORE:
            raise Denied('unapproved_node')
        impl = core.NODE_CLASS_MAPPINGS.get(kind)
        if impl is None or impl is not getattr(core, kind, None):
            raise Denied('unapproved_implementation')
        fields = node['inputs']
        if kind in ('LoadImage', 'LoadImageMask'):
            image = fields.get('image')
            if not isinstance(image, str) or image.endswith(('[output]', '[temp]')):
                raise Denied('input_only')
            if image.endswith('[input]') and not image.endswith(' [input]'):
                raise Denied('invalid_path')
            parts = relative(image.removesuffix(' [input]'))
            contained(input_dir, [slug, *parts])
        if kind in ('SaveImage', 'PreviewImage'):
            name = fields.get('filename_prefix', 'ComfyUI')
            relative(name)
            path = relative(prefix(name))
            if any('%' in part for part in path[:-1]):
                raise Denied('dynamic_directory')
            if kind == 'PreviewImage':
                contained(temp_dir, [slug, *path])
            else:
                contained(output_dir, path)
        for field in MODELS.get(kind, ()):
            name = relative(fields.get(field))[-1]
            if not name.lower().endswith('.safetensors'):
                raise Denied('model_format')


def submission_graph(payload, path):
    if not isinstance(payload, dict) or not isinstance(payload.get('prompt'), dict):
        raise Denied('invalid_graph')
    allowed = {'prompt'}
    if path != '/am/api/prompt':
        allowed.update(('front', 'number', 'client_id', 'prompt_id', 'extra_data',
                        'workflow_metadata', 'partial_execution_targets'))
    extra = payload.get('extra_data', {})
    targets = payload.get('partial_execution_targets')
    number = payload.get('number', 0)
    if (payload.keys() - allowed or type(payload.get('front', False)) is not bool
            or type(number) not in (int, float) or abs(number) > sys.float_info.max
            or not isinstance(payload.get('client_id', ''), str)
            or (payload.get('prompt_id') is not None and not isinstance(payload['prompt_id'], str))
            or not isinstance(payload.get('workflow_metadata', {}), dict)
            or not isinstance(extra, dict) or extra.keys() - {'extra_pnginfo'}
            or not isinstance(extra.get('extra_pnginfo', {}), dict)
            or (targets is not None and (not isinstance(targets, list) or any(
                not isinstance(t, str) or t not in payload['prompt'] for t in targets)))):
        raise Denied('invalid_envelope')
    return payload['prompt']


def admission(check, isolated):
    @web.middleware
    async def guard(request, handler):
        if request.method != 'POST' or request.path not in ROUTES:
            return await handler(request)
        try:
            if not isolated:
                raise Denied('isolation_required')
            try:
                if request.charset and request.charset.lower() not in ('utf-8', 'utf8'):
                    raise Denied('invalid_encoding')
                payload = await asyncio.to_thread(parse_submission, await request.text())
            except (ValueError, RecursionError, LookupError):
                raise Denied('invalid_graph') from None
            graph = submission_graph(payload, request.path)
            await asyncio.to_thread(check, graph, request.get('user_id'))
            return await handler(request)
        except Denied as exc:
            code = str(exc)
            request["am_workflow_denial"] = code
            LOG.warning('Workflow denied stage=http reason=%s', code)
            status = 400 if code in ('invalid_graph', 'invalid_envelope', 'ambiguous_json', 'invalid_number', 'invalid_encoding') else 403
            if code in ('isolation_required', 'policy_unavailable'):
                status = 503
            return web.json_response({'error': {'type': 'workflow_policy', 'details': code,
                'message': 'Workflow rejected by worker policy', 'extra_info': {'queued': False}},
                'node_errors': {}}, status=status)
    return guard
