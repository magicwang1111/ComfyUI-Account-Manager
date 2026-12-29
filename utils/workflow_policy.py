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
# Fixed contracts avoid invoking model and file discovery on untrusted requests.
CORE_SCHEMA = {
    'CLIPLoader': ({
        'clip_name': 'STRING', 'type': 'STRING', 'device': 'STRING',
    }, ('CLIP',)),
    'CLIPSetLastLayer': ({
        'clip': 'CLIP', 'stop_at_clip_layer': 'INT',
    }, ('CLIP',)),
    'CLIPTextEncode': ({
        'text': 'STRING', 'clip': 'CLIP',
    }, ('CONDITIONING',)),
    'CheckpointLoaderSimple': ({
        'ckpt_name': 'STRING',
    }, ('MODEL', 'CLIP', 'VAE')),
    'ConditioningAverage': ({
        'conditioning_to': 'CONDITIONING', 'conditioning_from': 'CONDITIONING',
        'conditioning_to_strength': 'FLOAT',
    }, ('CONDITIONING',)),
    'ConditioningCombine': ({
        'conditioning_1': 'CONDITIONING', 'conditioning_2': 'CONDITIONING',
    }, ('CONDITIONING',)),
    'ConditioningConcat': ({
        'conditioning_to': 'CONDITIONING', 'conditioning_from': 'CONDITIONING',
    }, ('CONDITIONING',)),
    'ConditioningSetArea': ({
        'conditioning': 'CONDITIONING', 'width': 'INT', 'height': 'INT', 'x': 'INT', 'y': 'INT',
        'strength': 'FLOAT',
    }, ('CONDITIONING',)),
    'ConditioningSetMask': ({
        'conditioning': 'CONDITIONING', 'mask': 'MASK', 'strength': 'FLOAT',
        'set_cond_area': 'STRING',
    }, ('CONDITIONING',)),
    'DualCLIPLoader': ({
        'clip_name1': 'STRING', 'clip_name2': 'STRING', 'type': 'STRING', 'device': 'STRING',
    }, ('CLIP',)),
    'EmptyImage': ({
        'width': 'INT', 'height': 'INT', 'batch_size': 'INT', 'color': 'INT',
    }, ('IMAGE',)),
    'EmptyLatentImage': ({
        'width': 'INT', 'height': 'INT', 'batch_size': 'INT',
    }, ('LATENT',)),
    'ImageBatch': ({
        'image1': 'IMAGE', 'image2': 'IMAGE',
    }, ('IMAGE',)),
    'ImageInvert': ({
        'image': 'IMAGE',
    }, ('IMAGE',)),
    'ImagePadForOutpaint': ({
        'image': 'IMAGE', 'left': 'INT', 'top': 'INT', 'right': 'INT', 'bottom': 'INT',
        'feathering': 'INT',
    }, ('IMAGE', 'MASK')),
    'ImageScale': ({
        'image': 'IMAGE', 'upscale_method': 'STRING', 'width': 'INT', 'height': 'INT',
        'crop': 'STRING',
    }, ('IMAGE',)),
    'ImageScaleBy': ({
        'image': 'IMAGE', 'upscale_method': 'STRING', 'scale_by': 'FLOAT',
    }, ('IMAGE',)),
    'KSampler': ({
        'model': 'MODEL', 'seed': 'INT', 'steps': 'INT', 'cfg': 'FLOAT', 'sampler_name': 'STRING',
        'scheduler': 'STRING', 'positive': 'CONDITIONING', 'negative': 'CONDITIONING',
        'latent_image': 'LATENT', 'denoise': 'FLOAT',
    }, ('LATENT',)),
    'KSamplerAdvanced': ({
        'model': 'MODEL', 'add_noise': 'STRING', 'noise_seed': 'INT', 'steps': 'INT',
        'cfg': 'FLOAT', 'sampler_name': 'STRING', 'scheduler': 'STRING', 'positive': 'CONDITIONING',
        'negative': 'CONDITIONING', 'latent_image': 'LATENT', 'start_at_step': 'INT',
        'end_at_step': 'INT', 'return_with_leftover_noise': 'STRING',
    }, ('LATENT',)),
    'LatentBlend': ({
        'samples1': 'LATENT', 'samples2': 'LATENT', 'blend_factor': 'FLOAT',
    }, ('LATENT',)),
    'LatentComposite': ({
        'samples_to': 'LATENT', 'samples_from': 'LATENT', 'x': 'INT', 'y': 'INT', 'feather': 'INT',
    }, ('LATENT',)),
    'LatentCrop': ({
        'samples': 'LATENT', 'width': 'INT', 'height': 'INT', 'x': 'INT', 'y': 'INT',
    }, ('LATENT',)),
    'LatentFlip': ({
        'samples': 'LATENT', 'flip_method': 'STRING',
    }, ('LATENT',)),
    'LatentFromBatch': ({
        'samples': 'LATENT', 'batch_index': 'INT', 'length': 'INT',
    }, ('LATENT',)),
    'LatentRotate': ({
        'samples': 'LATENT', 'rotation': 'STRING',
    }, ('LATENT',)),
    'LatentUpscale': ({
        'samples': 'LATENT', 'upscale_method': 'STRING', 'width': 'INT', 'height': 'INT',
        'crop': 'STRING',
    }, ('LATENT',)),
    'LatentUpscaleBy': ({
        'samples': 'LATENT', 'upscale_method': 'STRING', 'scale_by': 'FLOAT',
    }, ('LATENT',)),
    'LoadImage': ({
        'image': 'STRING',
    }, ('IMAGE', 'MASK')),
    'LoadImageMask': ({
        'image': 'STRING', 'channel': 'STRING',
    }, ('MASK',)),
    'LoraLoader': ({
        'model': 'MODEL', 'clip': 'CLIP', 'lora_name': 'STRING', 'strength_model': 'FLOAT',
        'strength_clip': 'FLOAT',
    }, ('MODEL', 'CLIP')),
    'PreviewImage': ({
        'images': 'IMAGE',
    }, ('IMAGE',)),
    'RepeatLatentBatch': ({
        'samples': 'LATENT', 'amount': 'INT',
    }, ('LATENT',)),
    'SaveImage': ({
        'images': 'IMAGE', 'filename_prefix': 'STRING',
    }, ('IMAGE',)),
    'SetLatentNoiseMask': ({
        'samples': 'LATENT', 'mask': 'MASK',
    }, ('LATENT',)),
    'UNETLoader': ({
        'unet_name': 'STRING', 'weight_dtype': 'STRING',
    }, ('MODEL',)),
    'VAEDecode': ({
        'samples': 'LATENT', 'vae': 'VAE',
    }, ('IMAGE',)),
    'VAEEncode': ({
        'pixels': 'IMAGE', 'vae': 'VAE',
    }, ('LATENT',)),
    'VAEEncodeForInpaint': ({
        'pixels': 'IMAGE', 'vae': 'VAE', 'mask': 'MASK', 'grow_mask_by': 'INT',
    }, ('LATENT',)),
    'VAELoader': ({
        'vae_name': 'STRING',
    }, ('VAE',)),
}
CORE = frozenset(CORE_SCHEMA)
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


def _node_contract(node, core):
    if (not isinstance(node, dict) or not isinstance(node.get('inputs'), dict)
            or node.keys() - {'class_type', 'inputs', '_meta'}):
        raise Denied('invalid_graph')
    meta = node.get('_meta', {})
    if (not isinstance(meta, dict) or meta.keys() - {'title'}
            or not isinstance(meta.get('title', ''), str)):
        raise Denied('invalid_graph')
    kind = node.get('class_type')
    if not isinstance(kind, str) or kind not in CORE:
        raise Denied('unapproved_node')
    impl = core.NODE_CLASS_MAPPINGS.get(kind)
    if impl is None or impl is not getattr(core, kind, None):
        raise Denied('unapproved_implementation')
    return CORE_SCHEMA[kind]


def _check_value(value, expected, contracts):
    if isinstance(value, list):
        if (len(value) != 2 or not isinstance(value[0], str) or value[0] not in contracts
                or type(value[1]) is not int or value[1] < 0):
            raise Denied('invalid_link')
        outputs = contracts[value[0]][1]
        if value[1] >= len(outputs) or outputs[value[1]] != expected:
            raise Denied('invalid_link')
    elif expected == 'STRING' and isinstance(value, str):
        return
    elif expected == 'INT' and type(value) is int:
        return
    elif expected == 'FLOAT' and type(value) in (float, int) and abs(value) <= sys.float_info.max:
        return
    else:
        raise Denied('invalid_input')


def check_graph(graph, core, slug, input_dir, output_dir, temp_dir, prefix):
    if not isinstance(graph, dict) or not graph:
        raise Denied('invalid_graph')
    if len(relative(slug)) != 1:
        raise Denied('invalid_owner')
    if any(not isinstance(key, str) or not key for key in graph):
        raise Denied('invalid_graph')
    contracts = {key: _node_contract(node, core) for key, node in graph.items()}
    for key, node in graph.items():
        kind = node['class_type']
        fields = node['inputs']
        allowed = contracts[key][0]
        if fields.keys() - allowed.keys():
            raise Denied('unknown_input')
        for name, value in fields.items():
            _check_value(value, allowed[name], contracts)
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
