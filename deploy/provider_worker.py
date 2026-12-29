"""Replace provider execution with RPC. Never inherit plugin runtime hooks."""
from collections import OrderedDict
from pathlib import Path
import tempfile
import threading
import time
from urllib.parse import urlencode

if __package__:
    from .provider_video import VIDEO_NAMES, VideoRefs
    from .provider_wire import text
else:
    from provider_video import VIDEO_NAMES, VideoRefs
    from provider_wire import text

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
                self.pending[job] = (now+3600, set(), VideoRefs(folder))
            _, used, refs = self.pending[job]
            require(node not in used and len(used) < 256)
            used.add(node)
            return refs


def parameters(schema, inputs):
    allowed = set(schema.get('required', {})) | set(schema.get('optional', {}))
    hidden = set(schema.get('hidden', {})) - allowed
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


def adapter(original, name, jobs):
    class Remote:
        FUNCTION = 'call_provider'

        @classmethod
        def INPUT_TYPES(cls):
            return original.INPUT_TYPES()

        def call_provider(self, **inputs):
            import folder_paths
            from comfy_execution.utils import get_executing_context
            context = get_executing_context()
            output = Path(folder_paths.get_output_directory()).resolve(strict=True)
            refs = jobs.claim(context, output)
            params = parameters(self.INPUT_TYPES(), inputs)
            if name in PREVIEWS:
                ref = params['video_url']
                path = refs.resolve(ref)
                url = '/api/view?' + urlencode(dict(type='output', subfolder=path.parent.name, filename=path.name))
                return {'ui': {'video_url': [url]}, 'result': (ref,)}
            import provider_client
            roots = tuple(root for root in (folder_paths.get_input_directory(), folder_paths.get_temp_directory(),
                                             refs.root) if Path(root).is_dir())
            result = provider_client.invoke(context.prompt_id, context.node_id, name, params,
                                            roots=roots, media_dir=refs.root)
            require(type(result) is tuple and len(result) == len(self.RETURN_TYPES))
            if name in VIDEO_NAMES:
                result = (refs.register(result[0]), *result[1:])
            return result

    if name in VIDEO_NAMES or name in PREVIEWS:
        # A cached reference must never be reused by another job.
        Remote.IS_CHANGED = staticmethod(lambda **kwargs: float('nan'))
    for attr in METADATA:
        if hasattr(original, attr):
            setattr(Remote, attr, getattr(original, attr))
    return Remote


def install(registry, enabled):
    jobs = Jobs()
    replacements = {name: adapter(registry[name], name, jobs) for name in enabled}
    registry.update(replacements)
