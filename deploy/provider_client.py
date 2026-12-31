"""Private API transport. Authentication is the kernel identity of the dedicated worker."""
import json
import os
import socket
import struct
import tempfile

if __package__:
    from . import provider_methods as methods, provider_wire as wire, provider_faults as faults
else:
    import provider_methods as methods, provider_wire as wire, provider_faults as faults

if __package__:
    from .provider_fields import EXTRA
else:
    from provider_fields import EXTRA

PLUGINS = {
    'gpt': 'ComfyUI-GPT-image', 'llm': 'ComfyUI-LLM', 'banana': 'ComfyUI-Nanobanana',
    'dream': 'ComfyUI-Seedream', 'tts': 'ComfyUI-TTS', 'seedance': 'ComfyUI-Seedance',
    'kling': 'Comfyui-Kling-Wrapper', 'wan': 'ComfyUI-Wan3.0-API',
}
PREVIEW = {'ComfyUI-Seedance Preview Video':'seedance', 'Comfyui-Kling-Wrapper Preview Video':'kling',
           'Wan 3.0 API Preview Video':'wan'}
TASK = 'ComfyUI-LLM Agent Task'
AGENT = 'ComfyUI-LLM Qwen Agent'
CONCAT = 'ComfyUI-LLM Timestamp Concat'
# Each extension has its own socket, UID and a single systemd credential.
EXTENSIONS = {
    'mps': 'ComfyUI-Super-Resolution',
    'las': 'ComfyUI-Super-Resolution',
    'mediakit': 'ComfyUI-Super-Resolution',
    'subtitle': 'ComfyUI-Subtitle',
    'speech': 'ComfyUI-TTS',
    'qimage': 'ComfyUI-Qwen-Image-Api',
    'genimage': 'ComfyUI-GPT-image',
    'nano': 'ComfyUI-Nanobanana',
    'wanvideo': 'ComfyUI-Wan3.0-API',
    'ark': 'ComfyUI-Seedance',
    'minih': 'ComfyUI-MiniMax-H3-API',
    'kvideo': 'Comfyui-Kling-Wrapper',
    'horse': 'ComfyUI-Happyhorse-Wrapper',
    'prep': 'ComfyUI-Video-Preprocess',
}
# Fixed class and output projection, never supplied by the caller.
NATIVE = {
    'TencentMPSVideoEnhance': ('mps', 'tencent_mps_video_enhance.TencentMPSVideoEnhance', 'P-t'),
    'LASVideoSuperResolution': ('las', 'video_super_resolution.LASVideoSuperResolution', 'P-t'),
    'VolcengineVideoEnhance': ('mediakit', 'volcengine_video_enhance.VolcengineVideoEnhance', 'P-t'),
    'TencentSubtitleBurn': ('subtitle', 'TencentSubtitleBurnNode', 'PS--s-'),
    'Tencent Subtitle Burn': ('subtitle', 'TencentSubtitleBurnNode', 'PS--s-'),
    'MiniMaxVoiceClone': ('speech', 'MiniMaxVoiceClone', 's'),
    'MiniMaxTextToSpeech': ('speech', 'MiniMaxTextToSpeech', 'A'),
    'Wan27ImageAPI': ('qimage', 'Wan27ImageAPI', 'II-'),
    'ComfyUI-GPT-image Generate': ('genimage', 'GPTImageGenerateNode', 'I-'),
    'ComfyUI-Nanobanana Nano Banana': ('nano', 'NanoBanana25Node', 'Is-'),
    'ComfyUI-Nanobanana Nano Banana 3': ('nano', 'NanoBanana3Node', 'Is-'),
    'Wan 3.0 API Text To Video': ('wanvideo', 'WanTextToVideo', 'V-t'),
    'Wan 3.0 API Frame To Video': ('wanvideo', 'WanFrameToVideo', 'V-t'),
    'Wan 3.0 API Query Task': ('wanvideo', 'WanQueryTask', 'sV-t-'),
    'HappyWan Preview Text To Video': ('wanvideo', 'happywan_nodes.HappyWanTextToVideo', 'Vt-'),
    'HappyWan Preview Frame To Video': ('wanvideo', 'happywan_nodes.HappyWanFrameToVideo', 'Vt-'),
    'HappyWan Preview Query Task': ('wanvideo', 'happywan_nodes.HappyWanQueryTask', 'sV-t-'),
    'ComfyUI-Seedance Text-to-Video': ('ark', 'SeedanceTextNode', 'Vt-'),
    'ComfyUI-Seedance First-Last-Frame-to-Video': ('ark', 'SeedanceFirstLastFrameNode', 'Vt-'),
    'ComfyUI-Seedance Asset Model-to-Video': ('ark', 'SeedanceAssetModelNode', 'Vt-'),
    'ComfyUI-Seedance Draft-to-Video': ('ark', 'SeedanceDraftToVideoNode', 'Vt-'),
    'ComfyUI-Seedance Get Asset': ('ark', 'SeedanceGetAssetNode', 'agss-s'),
    'ComfyUI-Seedance Trusted Person Asset': ('ark', 'SeedanceTrustedPersonAssetNode', 'agts-'),
    'ComfyUI-Seedance Upload Image Asset': ('ark', 'SeedanceUploadImageAssetNode', 'ats-'),
    'ComfyUI-Seedance Voice Clone V3 Train': ('ark', 'VoiceCloneV3TrainNode', 'ssnA-'),
    'ComfyUI-Seedance Voice Clone V3 Query': ('ark', 'VoiceCloneV3QueryNode', 'ssnnnA-'),
    'ComfyUI-Seedance Voice Clone V3 TTS': ('ark', 'VoiceCloneV3TTSNode', 'An-'),
    'MiniMax H3 Generate Video': ('minih', 'MiniMaxH3GenerateVideo', 'Vts--'),
    'MiniMax H3 Fast Generate Video': ('minih', 'MiniMaxH3FastGenerateVideo', 'Vts--'),
    'MiniMax H3 Max Generate Video': ('minih', 'MiniMaxH3MaxGenerateVideo', 'Vts--'),
    'MiniMax H3 Max Turbo Generate Video': ('minih', 'MiniMaxH3MaxTurboGenerateVideo', 'Vts--'),
    'MiniMax H3 Context IR': ('minih', 'MiniMaxH3ContextIR', 'sts-C'),
    'MiniMax H3 Regenerate 2K': ('minih', 'MiniMaxH3Regenerate2K', 'Vts-'),
    'MiniMax H3 Query Task': ('minih', 'MiniMaxH3QueryTask', 'Vsss-'),
    'MiniMax H3 List Tasks': ('minih', 'MiniMaxH3ListTasks', 'sn'),
    'MiniMax H3 Cancel Delete Task': ('minih', 'MiniMaxH3CancelDeleteTask', 'ss-'),
    'Comfyui-Kling-Wrapper Kling 4.5 Draft2Video': ('kvideo', 'nodes_v45.Kling45Draft2Video', 'Vtt-'),
    'Comfyui-Kling-Wrapper Kling 4.0 Text2Video': ('kvideo', 'nodes_v4.Kling4Text2Video', 'Vt'),
    'Comfyui-Kling-Wrapper Kling 4.0 Image2Video': ('kvideo', 'nodes_v4.Kling4Image2Video', 'Vt'),
    'Comfyui-Kling-Wrapper Kling 4.0 OmniVideo': ('kvideo', 'nodes_v4.Kling4OmniVideo', 'Vt'),
    'Comfyui-Kling-Wrapper Kling Video Task Query': ('kvideo', 'nodes_tasks.KlingVideoTaskQuery', 'Vtttsn-'),
    'Comfyui-Kling-Wrapper Image Generator': ('kvideo', 'ImageGeneratorNode', 'I'),
    'Comfyui-Kling-Wrapper Image Expander': ('kvideo', 'ImageExpanderNode', 'I'),
    'Comfyui-Kling-Wrapper Virtual Try On': ('kvideo', 'KolorsVirtualTryOnNode', 'I'),
    'Comfyui-Kling-Wrapper TextToAudio': ('kvideo', 'TextToAudioNode', 'tB'),
    'Comfyui-Kling-Wrapper TTS': ('kvideo', 'TTSNode', 'tBn-'),
    'Comfyui-Kling-Wrapper Custom Voice Create': ('kvideo', 'CustomVoiceCreateNode', 'ss-t-'),
    'Comfyui-Kling-Wrapper Custom Voice Query': ('kvideo', 'CustomVoiceQueryNode', 'ss-t-'),
    'Comfyui-Kling-Wrapper Avatar': ('kvideo', 'AvatarNode', 'Vt'),
    'Comfyui-Kling-Wrapper Video2Audio': ('kvideo', 'Video2AudioNode', 'tVtB'),
    'Comfyui-Kling-Wrapper Multi Images To Video': ('kvideo', 'MultiImagesToVideoNode', 'Vt'),
    'Comfyui-Kling-Wrapper Multi Modal Video Edit': ('kvideo', 'MultiModalVideoEditNode', 'Vt'),
    'Comfyui-Kling-Wrapper Clothing Dupe': ('kvideo', 'ClothingDupeNode', 'V-t-'),
    'Comfyui-Kling-Wrapper Video Extender': ('kvideo', 'VideoExtendNode', 'Vt'),
    'Comfyui-Kling-Wrapper Lip Sync': ('kvideo', 'LipSyncNode', 'Vt'),
    'Comfyui-Kling-Wrapper Effects': ('kvideo', 'EffectNode', 'Vt'),
    'Comfyui-Kling-Wrapper Advanced Element Create': ('kvideo', 'AdvancedCustomElementCreateNode', 'Et-'),
    'Comfyui-Kling-Wrapper Advanced Element Query': ('kvideo', 'AdvancedCustomElementQueryNode', 'Et-'),
    'Comfyui-Kling-Wrapper Advanced Element Delete': ('kvideo', 'AdvancedCustomElementDeleteNode', 't-'),
    'Comfyui-Kling-Wrapper Motion Control': ('kvideo', 'MotionControlNode', 'Vt'),
    'Video Preprocess Process Captions': ('prep', 'VideoPrepProcessCaptions', 'Ds'),
    'Video Preprocess Mask Faces (IMM)': ('prep', 'VideoPrepMaskFacesIMM', 'Dnss'),
    'ComfyUI-Happyhorse-Wrapper Text To Video': ('horse', 'HappyHorseTextToVideoNode', 'Vt'),
    'ComfyUI-Happyhorse-Wrapper Image To Video': ('horse', 'HappyHorseImageToVideoNode', 'Vt'),
    'ComfyUI-Happyhorse-Wrapper Reference To Video': ('horse', 'HappyHorseReferenceToVideoNode', 'Vt'),
    'ComfyUI-Happyhorse-Wrapper Video Edit': ('horse', 'HappyHorseVideoEditNode', 'Vt'),
}
# Only the home ledger selects these internal methods. Keep the original
# canvas class and job identity for replay and never post a second request.
BRIDGE = {
    methods.GROUP: ('ark', 'SeedanceCreateAssetGroupNode', 'gsss'),
    methods.UPLOAD: ('ark', 'SeedanceUploadAssetNode', 'agtss-'),
    'ComfyUI-Seedance First-Frame-to-Video': ('ark', 'SeedanceFirstFrameNode', 'Vt-'),
    'ComfyUI-Seedance Multimodal-to-Video': ('ark', 'SeedanceMultimodalNode', 'Vt-'),
    'Wan 3.0 API Reference To Video': ('wanvideo', 'WanReferenceToVideo', 'V-t'),
    **{'Comfyui-Kling-Wrapper Kling 4.5 '+kind+'2Video':
       ('kvideo','nodes_v45.Kling45'+kind+'2Video','Vttts-') for kind in ('Text','Image','Reference')},
    **{'Comfyui-Kling-Wrapper '+kind+'2Video': ('kvideo',kind+'2VideoNode','Vt') for kind in ('Text','Image')},
}
HANDLERS = {**NATIVE, **{'114 '+name:entry for name,entry in BRIDGE.items()}}


def dispatch_routes(graph, pending):
    kinds = {n['class_type'] for n in graph.values()}
    needed = {NATIVE[n][0] for n in kinds & NATIVE.keys()}
    # Existing Omni receipts and assets must stay together on the original service.
    if methods.OMNI in kinds:
        needed.discard('ark')
    return {node:'114 '+name for node,name in pending.items()
            if name in BRIDGE and BRIDGE[name][0] in needed}


PLUGINS.update(EXTENSIONS)
EXTRA = dict(EXTRA, **{name: (key,len(layout)) for name,(key,_,layout) in HANDLERS.items()})
EXTRA[TASK] = EXTRA['ComfyUI-LLM Agent SDK']
REMOTE = methods.SUPPORTED | {AGENT} | frozenset(EXTRA)
HEADER_LIMIT = 65536
TIMEOUT = 3900


def route(name):
    if name in EXTRA:
        return EXTRA[name][0]
    if name in PREVIEW:
        return PREVIEW[name]
    wire.require(name in REMOTE)
    if name == 'MiniMaxTextToSpeech':
        return 'tts'
    if name in ('HappyWan Preview Reference To Video', 'Wan 3.0 API Reference To Video'):
        return 'wan'
    for key, plugin in PLUGINS.items():
        if name.startswith(plugin+' '):
            return key
    raise ValueError('Unknown provider')


def enabled():
    keys = set(os.environ.get('AM114_PROVIDERS', '').split(',')) - {''}
    wire.require(keys <= PLUGINS.keys())
    if keys:
        keys.update(key for key in EXTENSIONS if os.path.exists(endpoint(key)))
    names = frozenset(name for name in REMOTE | PREVIEW.keys() if not name.startswith('114 ') and route(name) in keys)
    if 'minih' in keys:
        names |= {'MiniMax H3 Preview Video', 'MiniMax H3 Content Builder'}
    if 'kvideo' in keys:
        names |= {'Comfyui-Kling-Wrapper Preview Audio'}
    if 'horse' in keys:
        names |= {'ComfyUI-Happyhorse-Wrapper Preview Video'}
    if 'subtitle' in keys:
        names |= {'TencentPreviewVideo', 'Tencent Preview Video'}
    return names | {CONCAT} if keys & {'wan','seedance','kling'} else names


def endpoint(key):
    wire.require(key in PLUGINS)
    root = '/run/am114-check' if os.environ.get('AM114_ACCEPTANCE') == '1' else '/run/am114-providers'
    return f'{root}/{key}.sock'


def send(sock, obj):
    data = json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode('ascii')
    wire.require(len(data) <= HEADER_LIMIT)
    sock.sendall(struct.pack('!I',len(data))+data)


def receive(stream):
    size, = struct.unpack('!I', stream.read(4))
    wire.require(0 < size <= HEADER_LIMIT)
    data = stream.read(size)
    wire.require(len(data) == size)
    obj = json.loads(data.decode('ascii'))
    wire.require(type(obj) is dict)
    return obj


def transfer(source, target, size):
    wire.require(type(size) is int and 0 < size <= wire.MAX_BYTES)
    while size:
        data = source.read(min(1 << 20, size))
        wire.require(data and target.write(data) == len(data))
        size -= len(data)


def exchange(prompt_id, node_id, name, source, target):
    """One exchange only, with private seekable files. The owner decides how to persist it."""
    wire.require(name in REMOTE)
    if name == TASK:
        name = 'ComfyUI-LLM Agent SDK'
    size = source.seek(0, 2)
    wire.require(0 < size <= wire.MAX_BYTES)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(TIMEOUT+90)
        sock.connect(endpoint(route(name)))
        send(sock, dict(op='run', prompt=prompt_id, node=node_id, name=name, size=size))
        with sock.makefile('rb') as stream:
            wire.require(receive(stream) == {'status':'send'})
            source.seek(0)
            sock.sendfile(source)
            sock.shutdown(socket.SHUT_WR)
            reply = receive(stream)
            if reply.get('status') == 'failed':
                raise faults.Failure('Provider call failed', reply.get('code'))
            wire.require(reply.get('status') == 'ok')
            try:
                transfer(stream, target, reply['size'])
            except Exception:
                raise faults.Failure('Result transfer failed', 'received') from None


def invoke(prompt_id, node_id, name, params, *, roots, media_dir):
    try:
        wire.require(name in REMOTE)
        with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
            faults.call('media', 'Cannot encode input', wire.dump, params, source, roots=roots, request=True)
            exchange(prompt_id, node_id, name, source, target)
            target.seek(0)
            result = wire.load(target, media_dir=media_dir, request=False)
            wire.require(type(result) is tuple and len(result)==(EXTRA[name][1] if name in EXTRA else 3 if name==AGENT else len(methods.METHODS[name][2])))
            return result
    except Exception as exc:
        code = faults.classify(exc)
    raise RuntimeError(faults.public_message(code))
