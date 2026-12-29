"""Replace provider execution with RPC. Never inherit plugin runtime hooks."""
from collections import OrderedDict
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
    from .provider_fields import AGENT, CONCAT, GROUP, OMNI, UPLOAD, dynamic, slot
else:
    from provider_video import VIDEO_NAMES, VideoRefs
    from provider_wire import text, video_type
    from provider_fields import AGENT, CONCAT, GROUP, OMNI, UPLOAD, dynamic, slot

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

    def claim(self, context, output):
        require(context is not None and context.list_index in (None, 0))
        job, node = context.prompt_id, context.node_id
        require(type(job) is str and job and type(node) is str and node)
        with self.lock:
            now = time.monotonic()
            while self.pending and next(iter(self.pending.values()))[0] <= now:
                self.pending.popitem(last=False)
            if job not in self.pending:
                if len(self.pending) >= 128:
                    self.pending.popitem(last=False)
                folder = Path(tempfile.mkdtemp(prefix='video_', dir=output))
                self.pending[job] = (now+10800, set(), VideoRefs(folder))
            _, used, refs = self.pending[job]
            require(node not in used and len(used) < 256)
            used.add(node)
            return refs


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
    schema = original.GET_NODE_INFO_V1()['input'] if name == AGENT else original.INPUT_TYPES()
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
        if key in hidden or value is None:
            continue
        if key not in schema.get('required', {}) and type(value) is str and not value:
            continue
        if key == 'draft' and value is False:
            continue
        if key == 'output_format' and 'draft' in schema.get('optional', {}) and value == 'mp4':
            continue
        clean[key] = text(value) if type(value) is str else value
    return clean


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
            refs = jobs.claim(context, output)
            params = parameters(self.INPUT_TYPES(), inputs, name)
            if name in MERGERS or name in PREVIEWS:
                if name in MERGERS:
                    # Legacy filename_prefix never selects a filesystem location.
                    outputs = concatenate(refs, params['video_1'], params['video_2'])
                    ref = outputs[1]
                else:
                    ref = params['video_url']
                    outputs = (ref,)
                path = refs.resolve(ref)
                url = '/api/view?' + urlencode(dict(type='output', subfolder=path.parent.name, filename=path.name))
                return {'ui': {'video_url': [url]}, 'result': outputs}
            import provider_client
            roots = tuple(root for root in (folder_paths.get_input_directory(), folder_paths.get_temp_directory(),
                                             refs.root) if Path(root).is_dir())
            if deferred is None:
                result = provider_client.invoke(context.prompt_id, context.node_id, name, params,
                                                roots=roots, media_dir=refs.root)
            else:
                result = deferred(context.prompt_id, context.node_id, name, params, roots=roots, media_dir=refs.root)
                if result is None:
                    from comfy_execution.graph import ExecutionBlocker
                    return tuple(ExecutionBlocker(None) for _ in self.RETURN_TYPES)
            require(type(result) is tuple and len(result) == len(self.RETURN_TYPES))
            if name in VIDEO_NAMES:
                result = (refs.register(result[0]), *result[1:])
            return result

    if name in VIDEO_NAMES or name in PREVIEWS or name in MERGERS or name in (GROUP, UPLOAD):
        # A cached reference must never be reused by another job.
        Remote.IS_CHANGED = staticmethod(lambda **kwargs: float('nan'))
    for attr in METADATA:
        if hasattr(original, attr):
            setattr(Remote, attr, getattr(original, attr))
    return Remote


def install(registry, enabled, *, deferred=None):
    jobs = Jobs()
    if CONCAT in enabled:
        enabled = set(enabled) | MERGERS.intersection(registry)
    replacements = {name: adapter(registry[name], name, jobs, deferred) for name in enabled}
    registry.update(replacements)
    return jobs
