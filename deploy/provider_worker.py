"""Replace provider execution with RPC. Never inherit plugin runtime hooks."""
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import re
import shutil
from pathlib import Path
import tempfile
import subprocess
import secrets
import threading
import time
from urllib.parse import urlencode

if __package__:
    from .provider_video import VIDEO_NAMES, VideoRefs
    from .provider_wire import text, video_type
    from .provider_fields import AGENT, V3, CAPTIONS, QIMAGE, ADVANCED, SDK, GEMINI, CONCAT, GROUP, OMNI, UPLOAD, dynamic, slot
else:
    from provider_video import VIDEO_NAMES, VideoRefs
    from provider_wire import text, video_type
    from provider_fields import AGENT, V3, CAPTIONS, QIMAGE, ADVANCED, SDK, GEMINI, CONCAT, GROUP, OMNI, UPLOAD, dynamic, slot

if __package__:
    from .provider_client import NATIVE, TASK
else:
    from provider_client import NATIVE, TASK

AUDIO_PREVIEW = 'Comfyui-Kling-Wrapper Preview Audio'
WAN_IMAGE = 'Wan27ImageAPI'
BUILDER = 'MiniMax H3 Content Builder'
HORSE = 'ComfyUI-Happyhorse-Wrapper '
SUB_PREVIEW = {'TencentPreviewVideo', 'Tencent Preview Video'}
V3 = V3 | {WAN_IMAGE}
MERGERS = frozenset({CONCAT, 'ComfyUI-LLM Concat Video Files'})
PREVIEWS = SUB_PREVIEW | {HORSE+'Preview Video'} | frozenset({'ComfyUI-Seedance Preview Video', 'Comfyui-Kling-Wrapper Preview Video',
                      'Wan 3.0 API Preview Video', 'MiniMax H3 Preview Video'})
METADATA = ('RETURN_TYPES', 'RETURN_NAMES', 'OUTPUT_IS_LIST', 'OUTPUT_NODE', 'CATEGORY', 'DESCRIPTION',
            'OUTPUT_TOOLTIPS', 'DEPRECATED', 'EXPERIMENTAL', 'RELATIVE_PYTHON_MODULE', 'SEARCH_ALIASES')


def require(test):
    if not test:
        raise ValueError('Unsupported provider execution')


class Jobs:
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = OrderedDict()

    def drop(self, job):
        with self.lock:
            self.pending.pop(job, None)

    def published(self, job):
        with self.lock:
            return self.pending[job][2].published.copy() if job in self.pending else set()

    def claim(self, context, output):
        require(context is not None)
        index = 0 if context.list_index is None else context.list_index
        require(type(index) is int and index >= 0)
        job, node = context.prompt_id, context.node_id
        require(type(job) is str and job and type(node) is str and node)
        with self.lock:
            now = time.monotonic()
            while self.pending and next(iter(self.pending.values()))[0] <= now:
                self.pending.popitem(last=False)
            if job not in self.pending:
                if len(self.pending) >= 128:
                    self.pending.popitem(last=False)
                folder = Path(tempfile.mkdtemp(prefix='.video_', dir=output))
                refs = VideoRefs(folder)
                refs.published = set()
                refs.audio = {}
                self.pending[job] = (now+10800, {}, refs)
            _, used, refs = self.pending[job]
            occurrence = used.get((node, index), 0)
            used[node, index] = occurrence + 1
            if __package__:
                from .pool_calls import call_id
            else:
                from pool_calls import call_id
            return refs, call_id(node, index, occurrence)


class Ports(dict):
    def __init__(self, name, choices):
        super().__init__(choices)
        self.name = name

    def __contains__(self, key):
        return super().__contains__(key) or dynamic(self.name, key)

    def __missing__(self, key):
        if dynamic(self.name, key):
            return slot(self.name, key)
        raise KeyError(key)

    def get(self, key, default=None):
        return self[key] if key in self else default


def public_schema(original, name):
    if name == TASK:
        name = SDK
    schema = original.GET_NODE_INFO_V1()['input'] if name in V3 else original.INPUT_TYPES()
    # No original execution, lazy dispatch hook or hidden workflow data is required.
    result = {}
    for level in ('required', 'optional'):
        ports = {}
        for key, spec in schema.get(level, {}).items():
            if len(spec) > 1 and isinstance(spec[1], dict) and spec[1].get('lazy'):
                spec = (spec[0], {k: v for k, v in spec[1].items() if k != 'lazy'}, *spec[2:])
            if name == OMNI and key in ('duration', 'omni_reference_task_type'):
                tip = ('auto 可能按提示词判定为视频编辑。编辑原视频请选择 edit、duration=-1、ratio=adaptive，'
                       '输入视频须为 4–30 秒。要指定生成时长，请选择 reference。')
                spec = (spec[0], dict(spec[1], tooltip=tip), *spec[2:])
            if name in (SDK, GEMINI) and key == 'prompt':
                spec = ('STRING', dict(spec[1], tooltip='114 支持文本与参考图分析。输入“联网搜索”可请求供应商搜索。暂不支持成片、脚本和 OSS 发布。'))
            if name in (SDK, GEMINI) and key == 'publish_to_oss':
                spec = ('BOOLEAN', {'default': False, 'tooltip': '114 文本模式不支持发布到 OSS'})
            if name in NATIVE and key in ('base_url','api_key'):
                continue
            if name in NATIVE and key in ('resume_task_id','task_id','draft_id','identifier'):
                spec = (spec[0], dict(spec[1] if len(spec)>1 else {}, tooltip='114 · 仅支持本任务内上游节点返回的引用'))
            if name in NATIVE and key == 'video_url':
                tip = '114 · 本任务视频引用' if NATIVE[name][0] not in ('mps','las','mediakit','subtitle') else '114 · 公网 HTTPS 视频或本任务视频引用，留空可选择已上传视频'
                spec = (spec[0], dict(spec[1] if len(spec)>1 else {}, tooltip=tip))
            if name in NATIVE and key == 'local_video':
                spec = (spec[0], dict(spec[1] if len(spec)>1 else {}, tooltip='114 · 请选择当前工作区上传的视频'))
            ports[key] = spec
        result[level] = Ports(QIMAGE if name == WAN_IMAGE else name, ports) if level == 'optional' else ports
    return result


def concatenate(refs, one, two):
    import av
    files = [refs.resolve(one), refs.resolve(two)]
    tracks = []
    for path in files:
        with path.open('rb') as src, av.open(src, format='mov', options={'protocol_whitelist':'none'}) as media:
            stream = media.streams.video[0]
            require(media.duration and 0 < media.duration <= 600*av.time_base)
            tracks.append((stream.width, stream.height, bool(media.streams.audio), media.duration/av.time_base))
    width, height = tracks[0][:2]
    width, height = width + width % 2, height + height % 2
    require(width * height <= 4096*2160)
    args = ['/usr/bin/ffmpeg', '-nostdin', '-loglevel', 'error', '-n']
    filters = []
    for i, path in enumerate(files):
        args.extend(['-protocol_whitelist', 'file', '-f', 'mov', '-enable_drefs', '0', '-i', str(path)])
        filters.append(f'[{i}:v:0]scale={width}:{height}:force_original_aspect_ratio=decrease,'
                       f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p,setpts=PTS-STARTPTS[v{i}]')
        audio = f'[{i}:a:0]aresample=48000,aformat=channel_layouts=stereo,apad' if tracks[i][2] else 'anullsrc=r=48000:cl=stereo'
        filters.append(f'{audio},atrim=duration={tracks[i][3]:.6f},asetpts=PTS-STARTPTS[a{i}]')
    filters.append('[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]')
    output = refs.root/(secrets.token_hex(16)+'.mp4')
    args.extend(['-filter_complex_threads', '2', '-filter_complex', ';'.join(filters), '-map', '[v]', '-map', '[a]',
                 '-map_metadata', '-1', '-c:v', 'libx264', '-threads', '2', '-preset', 'veryfast', '-crf', '18',
                 '-fps_mode', 'vfr', '-c:a', 'aac', '-movflags', '+faststart', '-fs', '268435456', str(output)])
    try:
        subprocess.run(args, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=600)
        with av.open(str(output)) as joined:
            require(joined.duration and abs(joined.duration/av.time_base - sum(t[3] for t in tracks)) < .5)
        ref = refs.register(output)
        return video_type()(str(output)), ref
    except Exception:
        output.unlink(missing_ok=True)
        raise ValueError('Video merge unavailable') from None


def parameters(schema, inputs, name):
    if name == TASK:
        name = SDK
    allowed = set(schema.get('required', {})) | set(schema.get('optional', {}))
    hidden = {'dynprompt','unique_id','extra_pnginfo'} - allowed
    allowed.update(k for k in inputs if dynamic(QIMAGE if name == WAN_IMAGE else name, k))
    require(inputs.keys() <= allowed | hidden)
    clean = {}
    for key, value in inputs.items():
        # Only remote adapters own credentials. Local plugins can use ordinary
        # fields named token, endpoint, etc. without any gateway filtering.
        if re.fullmatch(r'api_?key|authorization|password|secret|credential|cookie|(?:access_|auth_)?token|base_url|callback_url|endpoint|api_url|private_key',key,re.I):
            require(value in ('',None,'{}'))
            continue
        if key in hidden or value is None:
            continue
        if key not in schema.get('required', {}) and type(value) is str and not value:
            continue
        if key == 'draft' and value is False:
            continue
        if key == 'output_format' and 'draft' in schema.get('optional', {}) and value == 'mp4':
            continue
        if name == GEMINI and key == 'prompt' and isinstance(value,str):
            found = re.findall(r'https://www\.tiktok\.com/@([A-Za-z0-9_.]{1,32}/video/[0-9]{10,24})(?=\s|$)',value)
            if len(found) == 1:
                clean['public_video'] = found[0]
                value = value.replace('https://www.tiktok.com/@'+found[0], '[TikTok]')
        clean[key] = text(value, field=key) if type(value) is str else value
    return clean


def caption_inputs(original, params):
    # Use the installed plugin for sampling, coordinates and preview. The service only sees frames.
    import math
    import sys
    import numpy as np
    import torch
    from PIL import Image
    plugin = sys.modules[original.__module__]
    model, rate, pad = (params[key] for key in ('vl_model','samples','pad'))
    require(model in plugin.vl.MODELS and type(rate) is int and 1 <= rate <= 10)
    work = plugin._work_dir('captions')
    path = plugin._materialize(params['video'], work)
    info = plugin.media.probe(path)
    count = max(1, math.ceil(info['duration'] * rate))
    require(count <= 120)
    directory = str(Path(work)/'frames')
    paths = plugin.captions.sample_frames(path, info['duration'], directory, count)
    frames = []
    for f in paths:
        with Image.open(f) as im:
            im.thumbnail((1280,1280))
            frames.append(torch.from_numpy(np.array(im.convert('RGB'))).unsqueeze(0).float()/255)
    def finish(result):
        replies = result[0]
        require(len(replies) == len(paths))
        raw, boxes = [], []
        for f, reply in zip(paths, replies):
            items = plugin.captions._parse_detections(reply)
            require(items is not None)
            pixels = plugin.captions.to_pixel_boxes(items, info['width'], info['height'], pad)
            require(len(pixels) == len(items) and all(a<c and b<d for a,b,c,d in pixels))
            raw.extend(dict(item, frame=Path(f).name) for item in items)
            boxes.extend(pixels)
        merge = plugin.captions.merge
        boxes = [[a,b,c-a,d-b] for a,b,c,d in merge(merge(boxes))]
        regions = plugin.subtitle_erase.limit_regions(boxes) if boxes else [[0,0,info['width'],info['height']]]
        preview = plugin._caption_preview(directory, count, info['duration'], regions)
        report = dict(model=model, boxes_px=boxes, raw=raw, ims_regions_px=regions, samples_per_second=rate,
                      sample_count=count, successful_frames=len(paths), partial=False, failed_frames=[], cache_hits=0)
        return plugin._dumps(boxes), plugin._dumps(report), preview
    return dict(model=model, frames=frames, prompt=plugin.captions.PROMPT), finish


VIDEO_PREFIX = {
    HORSE+'Preview Video': 'video/HappyHorse',
    'ComfyUI-Seedance Preview Video': 'Seedance',
    'Comfyui-Kling-Wrapper Preview Video': 'video/Kling',
    'Wan 3.0 API Preview Video': 'video/Wan3',
    'MiniMax H3 Preview Video': 'video/MiniMax',
}


def video_prefix(name, params, now):
    if name == CONCAT:
        return 'video/' + now.strftime('%Y%m%d-%H%M%S')
    if name in SUB_PREVIEW or name in NATIVE:
        return 'video/' + ('Subtitle' if name in SUB_PREVIEW else NATIVE[name][0]) + now.strftime('_%Y%m%d_%H%M%S')
    if name in VIDEO_PREFIX:
        return VIDEO_PREFIX[name] + now.strftime('_%Y%m%d_%H%M%S')
    require(name in MERGERS)
    prefix = params.get('filename_prefix') or 'video/Drama60s'
    require(isinstance(prefix,str) and len(prefix)<=200 and len(prefix.split('/'))<=6)
    for part in prefix.split('/'):
        require(re.fullmatch(r'[\w()\uff08\uff09 .,-]+',part) and part == part.strip(' .')
                and len(part.encode())<=230 and len(part)<=175)
    return prefix


def publish_video(refs, ref, name, params, output):
    import folder_paths
    source = refs.resolve(ref)
    # The isolated Linux root has no /etc/localtime. Use the account clock.
    prefix = video_prefix(name, params, datetime.now(timezone(timedelta(hours=8))))
    folder, stem, counter, sub, _ = folder_paths.get_save_image_path(prefix, str(output))
    folder = Path(folder)
    require(folder.resolve(strict=True) == folder == output/sub and folder.is_relative_to(output))
    suffix = source.suffix.lower()
    if name == 'ComfyUI-Seedance Preview Video':
        with source.open('rb') as stream:
            if stream.read(12)[4:] == b'ftypqt  ':
                suffix = '.mov'
    index = 0 if name == CONCAT else counter
    while True:
        tail = (f'_{index:03}' if index else '') if name == CONCAT else f'_{index:05}_'
        target = folder / (stem + tail + suffix)
        try:
            dst = target.open('xb')
            break
        except FileExistsError:
            index += 1
    try:
        with dst, source.open('rb') as src:
            shutil.copyfileobj(src, dst, 1 << 20)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    refs.published.add(target.relative_to(output).as_posix())
    return dict(type='output', subfolder=sub, filename=target.name)


def preview_audio(refs, ref, output):
    from comfy_extras.nodes_audio import load
    require(ref in refs.audio)
    source = refs.audio[ref]
    wave, rate = load(str(source))
    dest = output / ('Kling_'+secrets.token_hex(12)+source.suffix)
    with dest.open('xb') as stream, source.open('rb') as src:
        shutil.copyfileobj(src, stream)
    refs.published.add(dest.name)
    file = dict(type='output', subfolder='', filename=dest.name)
    return {'ui': {'audio':[file]}, 'result': ({'waveform':wave.unsqueeze(0),'sample_rate':rate},ref)}


def adapter(original, name, jobs, deferred=None):
    class Remote:
        FUNCTION = 'call_provider'

        @classmethod
        def INPUT_TYPES(cls):
            return public_schema(original, name)

        def call_provider(self, **inputs):
            import folder_paths
            from comfy_execution.utils import get_executing_context
            context = get_executing_context()
            output = Path(folder_paths.get_output_directory()).resolve(strict=True)
            refs, invocation = jobs.claim(context, output)
            route = NATIVE.get(name, ('', '', ''))[0]
            if name == BUILDER:
                return (parameters(self.INPUT_TYPES(), inputs, name),)
            if route in ('mps', 'mediakit', 'las', 'subtitle'):
                source = inputs.pop('video_url', '') or inputs.pop('video_file', '') or inputs.get('local_video')
                inputs.pop('vhs_video_info', None)
                inputs.pop('video_file', None)
                inputs['local_video'] = ''
                if route != 'subtitle':
                    inputs['video_url'] = ''
                if source:
                    if isinstance(source, str):
                        if source.startswith('https://'):
                            inputs['_remote'] = source
                            source = None
                        elif source.startswith('am114-video-'):
                            source = refs.resolve(source)
                        else:
                            source = Path(folder_paths.get_input_directory()) / source
                        if source is not None:
                            source = video_type()(str(source))
                    inputs['_media'] = source
            if name == AUDIO_PREVIEW:
                return preview_audio(refs, inputs['audio_url'], output)
            if route == 'kvideo':
                for field in ('reference_video','video_url','base_video_url'):
                    value = inputs.get(field)
                    if isinstance(value,str) and value.startswith('am114-video-'):
                        inputs['_media'] = video_type()(str(refs.resolve(value)))
                        inputs[field] = ''
                        break
            if name == HORSE+'Video Edit':
                inputs['_media'] = video_type()(str(refs.resolve(inputs.pop('video_url'))))
            media = inputs.pop('_media', None)
            remote = inputs.pop('_remote', None)
            params = parameters(self.INPUT_TYPES(), inputs, name)
            if remote:
                params['remote_source'] = remote
            if media is not None:
                params['media'] = media
            if name == WAN_IMAGE:
                refs_in = {k.split('.')[1]: params.pop(k) for k in list(params) if k.startswith('reference_images.')}
                if refs_in:
                    params['reference_images'] = refs_in
            if name == 'MiniMax H3 Regenerate 2K' and params.get('base_video_url'):
                params['base_video'] = video_type()(str(refs.resolve(params.pop('base_video_url'))))
                params['base_video_url'] = ''
            if name in MERGERS or name in PREVIEWS:
                if name in MERGERS:
                    outputs = concatenate(refs, params['video_1'], params['video_2'])
                    ref = outputs[1]
                else:
                    ref = params.get('video_url') or params['file_path']
                    outputs = (ref,)
                file = publish_video(refs, ref, name, params, output)
                url = '/api/view?' + urlencode(file)
                # Keep the widget URL and give ComfyUI jobs a native media descriptor.
                return {'ui': {'video_url': [url], 'video': [file]}, 'result': outputs}
            import provider_client
            roots = tuple(root for root in (folder_paths.get_input_directory(), folder_paths.get_temp_directory(),
                                             refs.root) if Path(root).is_dir())
            if name == CAPTIONS:
                params, finish = caption_inputs(original, params)
            if deferred is None:
                result = provider_client.invoke(context.prompt_id, invocation, name, params,
                                                roots=roots, media_dir=refs.root)
            else:
                result = deferred(context.prompt_id, invocation, name, params, roots=roots, media_dir=refs.root)
                if result is None:
                    from comfy_execution.graph import ExecutionBlocker
                    return tuple(ExecutionBlocker(None) for _ in self.RETURN_TYPES)
            if name == TASK:
                require(type(result) is tuple and len(result)==3 and isinstance(result[1],str))
                # The private queue parks the parent job. Its ID remains the lookup key.
                return {'ui':{'agent_task_id':[context.prompt_id], 'text':[result[1]]}, 'result':(context.prompt_id,)}
            require(type(result) is tuple and len(result) == len(self.RETURN_TYPES))
            if name == CAPTIONS:
                return finish(result)
            if name in NATIVE:
                layout = NATIVE[name][2]
                result = list(result)
                for i, kind in enumerate(layout):
                    if kind in 'PV' and result[i]:
                        if isinstance(result[i], list):
                            result[i] = [refs.register(path) for path in result[i]]
                        else:
                            result[i] = refs.register(result[i])
                    if kind == 'B' and result[i]:
                        suffix, chunks = result[i]
                        require(suffix in ('.mp3','.wav') and 0 < len(chunks) <= 64)
                        ref = 'am114-audio-'+secrets.token_hex(32)
                        path = refs.root/(ref+suffix)
                        with path.open('xb') as stream:
                            for chunk in chunks:
                                stream.write(bytes.fromhex(chunk))
                        refs.audio[ref] = path
                        result[i] = ref
                if 'P' in layout:
                    file = publish_video(refs, result[0], name, params, output)
                    result[2 if route == 'subtitle' else 1] = result[0]
                    if 'S' in layout and result[1]:
                        ext, content = result[1]
                        require(ext in ('.srt', '.ass', '.vtt'))
                        result[1] = content
                    return {'ui': {'video': [file], 'video_url': ['/api/view?' + urlencode(file)]}, 'result': tuple(result)}
                return tuple(result)
            if name in VIDEO_NAMES:
                result = (refs.register(result[0]), *result[1:])
            return result

    if name in (AUDIO_PREVIEW, BUILDER) or name in NATIVE or name in VIDEO_NAMES or name in PREVIEWS or name in MERGERS or name in (GROUP, UPLOAD):
        # A cached reference must never be reused by another job.
        Remote.IS_CHANGED = staticmethod(lambda **kwargs: float('nan'))
    for attr in METADATA:
        if hasattr(original, attr):
            setattr(Remote, attr, getattr(original, attr))
    if name == TASK:
        Remote.OUTPUT_NODE = True
        Remote.RETURN_TYPES = ('STRING',)
        Remote.RETURN_NAMES = ('task_id',)
        Remote.OUTPUT_IS_LIST = (False,)
        Remote.IS_CHANGED = staticmethod(lambda **kwargs: float('nan'))
        Remote.DESCRIPTION = '114 · 复用当前任务 ID，等待时释放执行实例。支持文本与图片分析，结果在当前任务历史中查看。'
    elif name in (QIMAGE, WAN_IMAGE):
        Remote.RETURN_TYPES = ('IMAGE', 'MASK', 'STRING')
        Remote.OUTPUT_IS_LIST = (True, True, False)
    elif name == ADVANCED:
        Remote.RETURN_TYPES = ('IMAGE','MASK','STRING','STRING','STRING','NANOBANANA3_CONVERSATION')
        Remote.OUTPUT_IS_LIST = (False,)*6
    elif name in (SDK, GEMINI):
        Remote.RETURN_TYPES = ('IMAGE', 'STRING', 'VIDEO')
        Remote.OUTPUT_IS_LIST = (False, False, True)
    return Remote


def segment_text(value):
    # Normalize common model formatting, then keep the plugin's strict count/order checks.
    import re
    value = value.replace('\r\n', '\n').replace('\r', '\n')
    return re.sub(r'(?m)^[ \t#*]*【(第[ \t]*[12一二][ \t]*段提示词|剪辑说明)】[ \t*]*[:：][ \t*]*',
                  r'【\1】\n', value)


def horse_schema(name):
    preview = name == HORSE+'Preview Video'
    fields, optional = {}, {}
    if preview:
        fields.update(video_url=('STRING', {'forceInput': True}), filename_prefix=('STRING', {'default': HORSE.strip()}),
                      save_output=('BOOLEAN', {'default': True}))
    else:
        if name.endswith('Image To Video'):
            fields['image'] = ('IMAGE',)
        if name.endswith('Reference To Video'):
            fields['reference_images'] = ('IMAGE',)
        if name.endswith('Video Edit'):
            fields['video_url'] = ('STRING', {'forceInput': True})
            optional['reference_images'] = ('IMAGE',)
        fields.update(prompt=('STRING', {'default':'','multiline':True}), resolution=(['720P','1080P'], {'default':'1080P'}))
        if name.endswith(('Text To Video','Reference To Video')):
            fields['ratio'] = (['16:9','9:16','1:1','4:3','3:4'], {'default':'16:9'})
        if 'video_url' not in fields:
            fields['duration'] = ([str(i) for i in range(3,16)], {'default':'5'})
        fields['watermark'] = ('BOOLEAN', {'default':True})
        if 'video_url' in fields:
            fields['audio_setting'] = (['auto','origin'], {'default':'auto'})
        fields['seed'] = ('INT', {'default':-1,'min':-1,'max':2147483647})

    class Schema:
        CATEGORY = HORSE.strip()
        RELATIVE_PYTHON_MODULE = 'custom_nodes.'+CATEGORY
        RETURN_NAMES = ('file_path',) if preview else ('video_url','task_id')
        RETURN_TYPES = ('STRING',)*len(RETURN_NAMES)
        OUTPUT_NODE = preview

        @staticmethod
        def INPUT_TYPES():
            return {'required':fields, 'optional':optional}
    return Schema


def install(registry, enabled, *, deferred=None):
    for name in enabled:
        if name.startswith(HORSE):
            registry.setdefault(name, horse_schema(name))
    jobs = Jobs()
    if CONCAT in enabled:
        enabled = set(enabled) | MERGERS.intersection(registry)
    split = 'ComfyUI-LLM Split Segments'
    if split in registry and deferred is not None:
        class Segments(registry[split]):
            def split(self, text):
                return super().split(segment_text(text))
        registry[split] = Segments
    replacements = {name: adapter(registry[name], name, jobs, deferred) for name in enabled if name in registry}
    registry.update(replacements)
    return jobs
