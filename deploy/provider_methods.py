"""Fixed methods in a single-provider service with a trusted registry.

The dispatcher binds a task identity, selects the plugin and controls outbound
network access. Only reviewed public inputs and result positions cross this layer.
"""
import asyncio
import inspect
import math
import os
import re
from pathlib import Path

if __package__:
    from . import provider_video, provider_faults as faults
    from .provider_fields import GROUP, UPLOAD, OMNI, dynamic, slot
    from .provider_wire import check_audio, require, tensor_size, text, video_source, video_type
else:
    import provider_video, provider_faults as faults
    from provider_fields import GROUP, UPLOAD, OMNI, dynamic, slot
    from provider_wire import check_audio, require, tensor_size, text, video_source, video_type


# Exact implementation, allowed input names and public result layout.
# I = floating-point RGB(A), T = text, X = discard provider diagnostics.
LLM = 'model thinking_level system_prompt user_prompt'
DREAM = 'prompt size output_format image'
BANANA = 'prompt seed aspect_ratio response_mode images system_prompt parallel_requests resolution thinking_level'
METHODS = {
    **provider_video.VIDEO_METHODS,
    GROUP: ('SeedanceCreateAssetGroupNode', 'name description project_name group_type', 'G---'),
    UPLOAD: ('SeedanceUploadAssetNode', 'group_id asset_type source_url project_name name wait_for_active image video audio', 'U-----'),
    'ComfyUI-GPT-image Edit': ('GPTImageEditNode',
        'prompt images model n size aspect_ratio quality background output_format input_fidelity', 'IX'),
    'ComfyUI-LLM Claude': ('ClaudeLLMNode', LLM+' image', 'TX'),
    'ComfyUI-LLM Gemini': ('GeminiLLMNode', LLM+' image video', 'TX'),
    'ComfyUI-LLM Qwen Bailian': ('BailianQwenNode', LLM+' image video', 'TX'),
    'ComfyUI-LLM Bailian ASR': ('BailianASRNode', 'video language timestamps diarization', 'TX'),
    'MiniMaxTextToSpeech': ('MiniMaxTextToSpeech', 'voice_id text model speed volume pitch', 'A'),
    'ComfyUI-LLM DeepSeek': ('DeepSeekLLMNode', LLM, 'TX'),
    'ComfyUI-LLM GPT': ('GPTLLMNode', LLM+' image', 'TX'),
    'ComfyUI-LLM Qwen': ('QwenLLMNode', 'model system_prompt user_prompt image', 'TX'),
    'ComfyUI-Nanobanana Nano Banana 2': ('NanoBanana31Node', BANANA+' include_thoughts', 'ITIX'),
    'ComfyUI-Nanobanana Nano Banana 2.1': ('NanoBanana21Node', BANANA+' include_thoughts', 'ITIX'),
    'ComfyUI-Nanobanana Nano Banana Pro': ('NanoBananaProNode', BANANA, 'ITX'),
    'ComfyUI-Seedream 5.0 Flash': ('Seedream50FlashNode', DREAM, 'I'),
    'ComfyUI-Seedream 5.0 Lite': ('Seedream50LiteNode', DREAM+' sequential_mode max_images web_search', 'I'),
    'ComfyUI-Seedream 5.0 Pro': ('Seedream50ProNode', DREAM, 'I'),
    'ComfyUI-Seedream 5.5': ('Seedream55Node', DREAM, 'I'),
}
SUPPORTED = frozenset(METHODS)
FUNCTIONS = {GROUP: 'create', UPLOAD: 'upload', 'ComfyUI-LLM Bailian ASR': 'transcribe', 'MiniMaxTextToSpeech': 'synthesize'}
LIMITS = {'pitch': (-12, 12), 'n': (1, 10), 'parallel_requests': (1, 8), 'seed': (0, 2**64-1), 'max_images': (1, 15)}


def image(value):
    import torch
    require(type(value) is torch.Tensor and value.ndim == 4 and value.shape[-1] in (3, 4))
    require(value.dtype == torch.float32 and value.layout == torch.strided and value.device.type == 'cpu')
    tensor_size(value.shape)
    low, high = torch.aminmax(value.detach())
    require(0 <= low.item() and high.item() <= 1)
    return value


def handle(kind, value):
    require(type(value) is str and re.fullmatch(r'am114-'+kind+r'-[0-9a-f]{64}', value))
    return value


def clean_inputs(cls, allowed, params, directory, *, name='', assets=None):
    require(type(params) is dict)
    extra = {key: slot(name, key) for key in params if dynamic(name, key)}
    require(params.keys() <= set(allowed.split()) | extra.keys())
    params = dict(params)
    if name in (GROUP, UPLOAD):
        require(assets is not None)
    if name == UPLOAD:
        params.setdefault('source_url', '')
        expected = {'Image':'image', 'Video':'video', 'Audio':'audio'}[params['asset_type']]
        require(params.keys() & {'image', 'audio', 'video'} == {expected})
    schema = cls.INPUT_TYPES()
    required = schema['required']
    fields = {**required, **schema.get('optional', {}), **extra}
    require(required.keys() <= params.keys() <= fields.keys())
    for key, value in params.items():
        spec = fields[key]
        kind = spec[0]
        if key == 'group_id' or key in extra and key.startswith('asset_'):
            reference = 'group' if key == 'group_id' else 'asset'
            resolved = assets.resolve(reference, handle(reference, value))
            require(type(resolved) is str and resolved)
            params[key] = resolved
        elif key == 'source_url':
            require(value == '')
        elif key == 'group_type':
            require(value == 'AIGC')
        elif key == 'project_name':
            require(type(value) is str and value in ('ailookora', spec[1].get('default')))
        elif key in ('name', 'description'):
            require(kind == 'STRING' and type(value) is str and len(text(value)) <= 1024)
        elif kind == 'IMAGE':
            image(value)
        elif kind == 'AUDIO':
            require(type(value) is dict and set(value) == {'waveform', 'sample_rate'})
            check_audio(value)
        elif kind == 'VIDEO':
            require(kind == 'VIDEO' and type(value) is video_type())
            source = value.get_stream_source()
            require(type(source) is str)
            # The wire decoder has already verified the container in this task directory.
            with video_source(source, (directory,)) as stream:
                if name == 'ComfyUI-LLM Bailian ASR':
                    import av
                    with av.open(stream, format='mov' if source.endswith('.mp4') else 'matroska',
                                 options={'protocol_whitelist': 'none', 'enable_drefs': '0',
                                          'use_absolute_path': '0'}) as media:
                        if not media.streams.audio:
                            raise faults.Failure('No audio stream', 'noaudio')
        elif key == 'voice_id':
            require(kind == 'STRING' and type(value) is str and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value))
            require(value in os.environ.get('AM114_TTS_VOICES', '').split(','))
        elif key in ('speed', 'volume'):
            low, high = (0.5, 2) if key == 'speed' else (0, 10)
            require(kind == 'FLOAT' and type(value) in (int, float) and math.isfinite(value) and low <= value <= high)
        elif key in ('camera_control_value', 'cfg_scale'):
            require(kind == 'FLOAT' and type(value) in (int, float) and math.isfinite(value))
            require(spec[1]['min'] <= value <= spec[1]['max'])
        elif key in ('prompt', 'system_prompt', 'user_prompt', 'text', 'negative_prompt'):
            require(kind == 'STRING' and type(value) is str and len(value.encode('utf8')) <= 131072)
            text(value)
        elif key in LIMITS:
            low, high = LIMITS[key]
            if key == 'seed' and cls.__name__ == 'WanReferenceToVideo':
                low, high = -1, 2147483647
            require(kind == 'INT' and type(value) is int and low <= value <= high)
            if len(spec) > 1:
                require(spec[1].get('min', low) <= value <= spec[1].get('max', high))
        elif key == 'duration' and type(value) is int:
            require(type(kind) in (tuple, list) and value in kind)
        elif key == 'generate_audio' and name == OMNI:
            require(type(kind) in (tuple, list) and type(value) is str and text(value) in kind)
        elif key in ('web_search', 'include_thoughts', 'timestamps', 'diarization', 'wait_for_active',
                     'watermark', 'audio', 'return_last_frame', 'generate_audio'):
            require(kind == 'BOOLEAN' and type(value) is bool)
            require(key != 'web_search' or not value)
        else:
            # The trusted plugin, never the caller, defines model and enum choices.
            require(type(value) is str and len(value) <= 256 and type(kind) in (tuple, list))
            require(text(value) in kind)
    if name == OMNI and params.get('omni_reference_task_type') == 'edit' and params.get('duration') not in ('-1', -1):
        raise faults.Failure('Seedance task constraint', 'editduration')
    return dict(params)


def clean_output(result, layout):
    if type(result) is dict:
        result = result['result']
    require(type(result) in (list, tuple) and len(result) == len(layout))
    public = []
    for kind, item in zip(layout, result):
        if kind == 'I':
            public.append(image(item))
        elif kind == 'A':
            require(type(item) is dict and set(item) == {'waveform', 'sample_rate'})
            check_audio(item)
            public.append(item)
        elif kind == 'T':
            require(type(item) is str and len(item.encode('utf8')) <= 1 << 20)
            public.append(text(item))
        else:
            public.append('{}')
    return tuple(public)


async def invoke_async(registry, name, params, directory, *, assets=None):
    phase = 'request'
    try:
        require(type(name) is str and name in SUPPORTED)
        root = Path(directory)
        require(root.is_absolute() and root.is_dir() and root.resolve() == root and root.parent != root)
        expected, fields, layout = METHODS[name]
        cls = registry[name]
        method = FUNCTIONS.get(name, 'generate')
        require(cls.__name__ == expected and cls.FUNCTION == method)
        kwargs = clean_inputs(cls, fields, params, root, name=name, assets=assets)
        if name in provider_video.VIDEO_NAMES:
            hosts = provider_video.approved_hosts(name)
        generate = getattr(cls(), method)
        inspect.signature(generate).bind(**kwargs)
        phase = 'unknown'
        result = generate(**kwargs)
        if inspect.isawaitable(result):
            result = await result
        phase = 'response'
        if name in (GROUP, UPLOAD):
            if type(result) is dict:
                result = result['result']
            require(type(result) in (list, tuple) and len(result) == len(layout))
            require(type(result[0]) is str and 0 < len(result[0]) <= 256)
            if name == GROUP:
                ref = handle('group', assets.issue('group', result[0]))
                return ref, text(result[1]), text(result[2]), text(result[3])
            ref = handle('asset', assets.issue('asset', result[0]))
            return ref, params['group_id'], '', text(result[3]), text(result[4]), ''
        if name in provider_video.VIDEO_NAMES:
            if type(result) is dict:
                result = result['result']
            require(type(result) in (list, tuple) and len(result) == len(layout))
            phase = 'result'
            path = await provider_video.download_result(result[0], root, hosts)
            return (path, *('{}' if k == 'X' else '' for k in layout[1:]))
        return clean_output(result, layout)
    except Exception as exc:
        code = faults.classify(exc, phase)
    raise faults.Failure('Provider request or response unavailable', code)


def invoke(registry, name, params, directory, *, assets=None):
    return asyncio.run(invoke_async(registry, name, params, directory, assets=assets))
