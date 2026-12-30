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

MERGERS = frozenset({CONCAT, 'ComfyUI-LLM Concat Video Files'})
PREVIEWS = frozenset({'ComfyUI-Seedance Preview Video', 'Comfyui-Kling-Wrapper Preview Video',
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
            ports[key] = spec
        result[level] = Ports(name, ports) if level == 'optional' else ports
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
    allowed = set(schema.get('required', {})) | set(schema.get('optional', {}))
    hidden = {'dynprompt','unique_id','extra_pnginfo'} - allowed
    allowed.update(k for k in inputs if dynamic(name, k))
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
    'ComfyUI-Seedance Preview Video': 'Seedance',
    'Comfyui-Kling-Wrapper Preview Video': 'video/Kling',
    'Wan 3.0 API Preview Video': 'video/Wan3',
    'MiniMax H3 Preview Video': 'video/MiniMax',
}


def video_prefix(name, params, now):
    if name == CONCAT:
        return 'video/' + now.strftime('%Y%m%d-%H%M%S')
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
            params = parameters(self.INPUT_TYPES(), inputs, name)
            if name in MERGERS or name in PREVIEWS:
                if name in MERGERS:
                    outputs = concatenate(refs, params['video_1'], params['video_2'])
                    ref = outputs[1]
                else:
                    ref = params['video_url']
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
            require(type(result) is tuple and len(result) == len(self.RETURN_TYPES))
            if name == CAPTIONS:
                return finish(result)
            if name in VIDEO_NAMES:
                result = (refs.register(result[0]), *result[1:])
            return result

    if name in VIDEO_NAMES or name in PREVIEWS or name in MERGERS or name in (GROUP, UPLOAD):
        # A cached reference must never be reused by another job.
        Remote.IS_CHANGED = staticmethod(lambda **kwargs: float('nan'))
    for attr in METADATA:
        if hasattr(original, attr):
            setattr(Remote, attr, getattr(original, attr))
    if name == QIMAGE:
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


def install(registry, enabled, *, deferred=None):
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
