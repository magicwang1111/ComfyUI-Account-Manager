"""One trusted plugin per disposable, jailed, unprivileged service process.

Mount only its reviewed code at /provider/plugin (root owned, read-only),
use LoadCredential=config.local.json:... for this plugin only. No startup
hooks or ComfyUI server. The parent supplies the RPC pipes, OS isolation,
resource limits, network egress control and lifecycle. Never reuse the child.
"""
import ast
import importlib
import logging
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from types import ModuleType

if __package__:
    from . import provider_faults as faults
    from .provider_methods import METHODS, FUNCTIONS
else:
    import provider_faults as faults
    from provider_methods import METHODS, FUNCTIONS

SOURCE = Path('/provider/plugin')
PACKAGE = '_am114_provider'
GPT = 'ComfyUI-GPT-image'
LLM = 'ComfyUI-LLM'
BANANA = 'ComfyUI-Nanobanana'
DREAM = 'ComfyUI-Seedream'
TTS = 'ComfyUI-TTS'
SEED = 'ComfyUI-Seedance'
WAN = 'ComfyUI-Wan3.0-API'
KLING = 'Comfyui-Kling-Wrapper'
VIDEO = (SEED, WAN, KLING)
PLUGINS = (GPT, LLM, BANANA, DREAM, TTS, *VIDEO)
VAPEUR = 'api.vapeur.ai'
DASH = 'dashscope.aliyuncs.com'
UPLOAD = {'dashscope-file-mgr.oss-cn-beijing.aliyuncs.com', 'dashscope-instant.oss-cn-beijing.aliyuncs.com',
          'dashscope-instant.oss-cn-hangzhou.aliyuncs.com'}
RESULT = {'dashscope-result-bj.oss-cn-beijing.aliyuncs.com', 'dashscope-result.oss-cn-beijing.aliyuncs.com'}


def check(ok):
    if not ok:
        raise ValueError('Provider policy denied')


def model_studio_host(plugin, credential):
    key = {LLM: 'BAILIAN_BASE_URL', WAN: 'bailian_base_url'}.get(plugin)
    if key is None:
        return DASH
    return _bailian().configured(credential, key)


def _bailian():
    if __package__:
        return importlib.import_module('.provider_bailian', __package__)
    return importlib.import_module('provider_bailian')


def __getattr__(name):
    # Previously installed operator probes still call runtime.provider_bailian.configured().
    if name == 'provider_bailian':
        return _bailian()
    raise AttributeError(name)


def oss_host(credential):
    import json
    options = json.loads(credential.read_text(encoding='utf-8-sig'))
    bucket = str(options.get('oss_bucket') or '').strip()
    endpoint = str(options.get('oss_endpoint') or 'oss-cn-hangzhou.aliyuncs.com').strip()
    endpoint = endpoint.removeprefix('https://').rstrip('/')
    host = bucket + '.' + endpoint
    return host if re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]\.oss-cn-[a-z0-9-]+\.aliyuncs\.com',host) else None


def video_target(plugin, request, storage, dash=DASH):
    url = request.url
    host, path, method = url.host, url.path, request.method
    if storage and host == storage:
        check(method in ('PUT','DELETE') and not url.query and path != '/')
        check(request.headers.get('authorization','').startswith('OSS '))
        return
    if plugin == SEED:
        if host == 'ark.cn-beijing.volcengineapi.com':
            check(method == 'POST' and path == '/' and len(url.params.multi_items()) == 2)
            check(url.params.get('Action') in ('CreateAssetGroup','CreateAsset','GetAsset'))
            check(url.params.get('Version') == '2024-01-01')
            return
        check(not url.query)
        if host == 'operator.las.cn-shanghai.volces.com':
            if path.startswith('/api/v1/open/'):
                check(method == 'POST' and path in ('/api/v1/open/CreateAssetGroup','/api/v1/open/CreateAsset','/api/v1/open/GetAsset'))
                return
            prefix = '/api/v1'
        else:
            check(host == 'ark.cn-beijing.volces.com')
            prefix = '/api/v3'
        submit = prefix + '/contents/generations/tasks'
        poll = submit + '/'
    elif plugin in (WAN, KLING) and host == 'vod.tencentcloudapi.com':
        check(path == '/' and method == 'POST' and not url.query)
        check(request.headers.get('x-tc-action') in ('CreateAigcVideoTask','DescribeTaskDetail'))
        return
    elif plugin == WAN:
        if host == VAPEUR:
            submit, poll = '/qwen/api/v1/services/aigc/video-generation/generation', '/qwen/api/v1/tasks/video/'
        elif host == 'model-router.edu-aliyun.com':
            submit, poll = '/v1/videos/generations', '/v1/tasks/'
        else:
            check(host in (dash,'aiopenapi.kuaizi.cn'))
            submit, poll = '/api/v1/services/aigc/video-generation/video-synthesis', '/api/v1/tasks/'
    else:
        check(plugin == KLING)
        if host == VAPEUR:
            check(method == 'POST' and not url.query and re.fullmatch(r'/v1/kling/(text|image)-to-video/(submit|describe)',path))
            return
        check(host in ('api-beijing.klingai.com','api-singapore.klingai.com'))
        if method == 'GET' and path == '/tasks':
            check(len(url.params.multi_items()) == 1 and set(url.params) <= {'task_ids','external_task_ids'})
            return
        check(not url.query and ((method == 'POST' and re.fullmatch(
            r'/(?:v1/videos/(?:text|image)2video|(?:text|image)-to-video/kling-(?:3\.0-turbo|4\.5-preview|4\.0)|omni-video/kling-4\.0)',path))
            or (method == 'GET' and re.fullmatch(r'/v1/videos/(?:text|image)2video/[\w-]{1,160}',path))))
        return
    check(not url.query and ((method == 'POST' and path == submit) or
          (method == 'GET' and re.fullmatch(re.escape(poll)+r'[a-zA-Z0-9_-]{1,160}',path))))


def target(plugin, request, storage=None, dash=DASH):
    """Reject unreviewed HTTP operations, even those originating from responses."""
    url = request.url
    host, path, method = url.host, url.path, request.method
    check(url.scheme == 'https' and url.port in (443, None) and not url.userinfo and not url.fragment)
    check(request.headers.get('host') in (host, host+':443') and 'cookie' not in request.headers)
    if plugin in VIDEO:
        return video_target(plugin,request,storage,dash)
    if plugin == LLM and host in UPLOAD | RESULT:
        check(not {'authorization','x-api-key','x-goog-api-key'}.intersection(request.headers.keys()))
        check((host in UPLOAD and method == 'POST' and path == '/') or
              (host in RESULT and method == 'GET' and path.lower().endswith(('.json','.jpg','.jpeg','.png','.webp'))))
        return
    if plugin == LLM and host == dash and method == 'GET':
        check((path == '/api/v1/uploads' and url.params.get('action') == 'getPolicy') or
              re.fullmatch(r'/api/v1/tasks/[a-zA-Z0-9_-]{1,128}', path))
        return
    check(method == 'POST' and not url.query)
    if plugin == GPT:
        check(host in ('aihubmix.com', VAPEUR, 'api.openai.com') and path == '/v1/images/edits')
    elif plugin == DREAM:
        check(host == 'ark.cn-beijing.volces.com' and path == '/api/v3/images/generations')
    elif plugin == BANANA:
        check(host in ('aihubmix.com', VAPEUR) and
              re.fullmatch(r'/(?:gemini/)?v1beta/models/[a-zA-Z0-9._-]+:generateContent', path))
    elif plugin == LLM and host == dash:
        check(path in ('/compatible-mode/v1/chat/completions', '/compatible-mode/v1/responses',
                       '/compatible-mode/v1/images/generations', '/api/v1/services/aigc/multimodal-generation/generation',
                       '/api/v1/services/audio/asr/transcription'))
    else:
        check(plugin == LLM and host == VAPEUR and (
            path in ('/v1/chat/completions','/v1/responses','/claude/v1/messages',
                     '/qwen/api/v1/services/aigc/multimodal-generation/generation') or
            re.fullmatch(r'/gemini/v1beta/models/[a-zA-Z0-9._-]+:generateContent', path)))


class NoSpeech(Exception):
    pass


def asr_status(output):
    results = output.get('results') or []
    if output.get('task_status') in ('SUCCEEDED', 'FAILED') and len(results) <= 1:
        detail = results[0] if results else {}
        if (detail.get('code') or output.get('code')) == 'SUCCESS_WITH_NO_VALID_FRAGMENT':
            raise NoSpeech()
    if output.get('task_status') == 'SUCCEEDED' and len(results) == 1:
        return asr_result(results[0].get('transcription_url'))


def asr_result(value):
    import httpx
    if not isinstance(value, str) or not value.isascii() or len(value) > 16384:
        raise faults.Failure('Missing transcription', 'result')
    url = httpx.URL(value)
    if (url.scheme != 'https' or url.port not in (None, 443) or url.fragment or url.userinfo
            or url.host not in RESULT | {'dashscope-a717.oss-accelerate.aliyuncs.com',
                                         'dashscope-result-wlcb.oss-cn-wulanchabu.aliyuncs.com'}
            or not url.path.lower().endswith('.json')):
        raise faults.Failure('Unapproved transcription', 'result')
    return url


def guard_http(plugin, storage=None, dash=DASH):
    import httpx

    # A disposable provider process handles one job. Bind the extra ASR download
    # to the exact signed result returned by that job's authenticated task poll.
    transcription = None

    def options(kwargs):
        check(not any(kwargs.get(key) for key in ('proxy', 'proxies', 'mounts', 'transport', 'auth', 'event_hooks')))
        kwargs.update(trust_env=False, follow_redirects=False, verify=True)

    class Client(httpx.Client):
        def __init__(self, **kwargs):
            options(kwargs)
            super().__init__(**kwargs)

        def send(self, request, **kwargs):
            target(plugin, request, storage, dash)
            kwargs['follow_redirects'] = False
            return super().send(request, **kwargs)

    class AsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            options(kwargs)
            super().__init__(**kwargs)

        async def send(self, request, **kwargs):
            nonlocal transcription
            url = request.url
            kwargs['follow_redirects'] = False
            if transcription is not None and url == transcription:
                transcription = None
                check(request.method == 'GET' and request.headers.get('host') == url.host)
                check(not {'authorization','cookie','x-api-key','x-goog-api-key'}.intersection(request.headers.keys()))
                return await super().send(request, **kwargs)
            target(plugin, request, storage, dash)
            response = await super().send(request, **kwargs)
            if (plugin == LLM and url.host == dash and request.method == 'GET'
                    and url.path.startswith('/api/v1/tasks/') and response.status_code == 200):
                output = response.json().get('output', {})
                transcription = asr_status(output)
            return response

    # Install before importing the plugin's client subclasses in this one-use process.
    httpx.Client, httpx.AsyncClient = Client, AsyncClient

    if plugin in VIDEO:
        import requests

        class Session(requests.Session):
            def __init__(self):
                super().__init__()
                self.trust_env = False

            def send(self, request, **kwargs):
                target(plugin, httpx.Request(request.method, request.url, headers=request.headers), storage, dash)
                kwargs.update(allow_redirects=False, proxies={}, verify=True)
                return super().send(request, **kwargs)

        requests.Session = requests.sessions.Session = Session


def setup_tts(module, credential):
    import requests

    class Session(requests.Session):
        def __init__(self):
            super().__init__()
            self.trust_env = False

        def send(self, request, **kwargs):
            check(request.method == 'POST' and request.url == 'https://api.minimaxi.com/v1/t2a_v2')
            kwargs.update(allow_redirects=False, proxies={}, verify=True)
            return super().send(request, **kwargs)

    client, load = module.MiniMaxClient, module.load_api_key
    module.MiniMaxClient = lambda key: client(key, session=Session())
    module.load_api_key = lambda: load(credential)


def select_module(file, plugin, classes):
    # Compile only reviewed declarations from these two monolithic modules.
    # Exclude the agent runtime, server registrations, SaveImage and their imports.
    path = SOURCE/file
    tree = ast.parse(path.read_bytes(), filename=str(path))
    if plugin == LLM:
        tree.body = [node for node in tree.body if (
            isinstance(node, ast.Import) and all(a.name in ('json','asyncio') for a in node.names) or
            isinstance(node, ast.ImportFrom) and node.level == 1 and node.module in ('llm','models','bailian') or
            isinstance(node, ast.FunctionDef) and node.name == '_api_guidance' or
            isinstance(node, ast.ClassDef) and node.name in classes | {'_BaseLLMNode'})]
    else:
        tree.body = [node for node in tree.body if not (
            isinstance(node, ast.ImportFrom) and node.module == 'nodes' or
            isinstance(node, ast.ClassDef) and node.name == 'SeedreamSaveImageNode' or
            isinstance(node, ast.Assign) and any(getattr(t,'id','').startswith('NODE_CLASS_') or
                getattr(t,'id','').startswith('NODE_DISPLAY_') for t in node.targets))]
    module = ModuleType(PACKAGE + '.nodes')
    module.__file__, module.__package__ = str(path), PACKAGE
    sys.modules[module.__name__] = module
    exec(compile(tree, str(path), 'exec'), module.__dict__)
    return module


def seedance_errors(video):
    # The native poller calls this only on terminal failure, then drops error.code.
    describe = video.describe_task_error

    def describe_error(task):
        code = faults.seedance_constraint(task)
        if code:
            raise faults.Failure('Seedance task constraint', code)
        return describe(task)

    video.describe_task_error = describe_error


def setup_video(plugin, credential):
    import httpx
    from types import SimpleNamespace
    from comfy.cli_args import args
    args.cpu = True
    # Never instantiate PromptServer or delegate back to the worker's submit hook.
    sys.modules['server'] = None
    if plugin == KLING:
        # Only the excluded audio preview inherits this server-dependent type.
        sys.modules['comfy_extras.nodes_audio'] = SimpleNamespace(LoadAudio=object)
    if plugin == WAN:
        config = importlib.import_module(PACKAGE+'.config')
        load = config.load_json_config
        config.load_json_config = lambda: load(credential)
        config._value = lambda data,key,env,default=None: data[key] if config._present(data,key) else default
    module = importlib.import_module(PACKAGE+'.nodes')
    module._archive_reference = lambda data: None
    module._workflow_hook = lambda: None
    module.CONFIG_JSON_PATH = credential
    module._load_env_value = module._load_legacy_config_value = lambda *keys: ''
    if plugin == WAN:
        happy = importlib.import_module(PACKAGE+'.happywan_nodes')
        module.HappyWanReferenceToVideo = happy.HappyWanReferenceToVideo
    elif plugin == SEED:
        seedance_errors(sys.modules[PACKAGE+'.api.video'])
        # The module-level HTTPX helpers otherwise instantiate their own unguarded client.
        def put(url, *, timeout, **kwargs):
            with httpx.Client(timeout=timeout) as client:
                return client.put(url, **kwargs)
        upload = sys.modules[PACKAGE+'.api.upload']
        upload.httpx = SimpleNamespace(HTTPError=httpx.HTTPError, put=put)
        upload.upload_file_to_tmpfiles = lambda *a, **kw: check(False)
    elif plugin == KLING:
        sys.modules[PACKAGE+'.api.client'].DEFAULT_CONNECT_RETRY_COUNT = 1
        module._upload_file_to_temporary_media_host = module._upload_file_to_oss
        v45 = importlib.import_module(PACKAGE+'.nodes_v45')
        module.Kling45Image2Video = v45.Kling45Image2Video
        module.Kling45Text2Video = v45.Kling45Text2Video
        module.Kling45Reference2Video = v45.Kling45Reference2Video
        module.Kling4OmniVideo = importlib.import_module(PACKAGE+'.nodes_v4').Kling4OmniVideo
    return module


def setup(plugin, credential, classes):
    package = ModuleType(PACKAGE)
    package.__path__ = [str(SOURCE/'py' if plugin in (GPT, BANANA, SEED, KLING) else SOURCE)]
    sys.modules[PACKAGE] = package
    if plugin in VIDEO:
        module = setup_video(plugin, credential)
    elif plugin == LLM:
        module = select_module('nodes.py', plugin, classes)
        llm = sys.modules[PACKAGE+'.llm']
        llm.CONFIG_PATH = credential
        load = llm.load_config
        llm.load_config = sys.modules[PACKAGE+'.bailian'].load_config = lambda: dict(load(), request_retries=0)
        bailian = sys.modules[PACKAGE+'.bailian']
        transcribe = bailian.BailianClient.transcribe

        async def transcript(self, file_url, parameters):
            try:
                return await transcribe(self, file_url, parameters)
            except NoSpeech:
                return {}, {'transcripts': []}

        bailian.BailianClient.transcribe = transcript
        sys.modules[PACKAGE+'.api_client']._use_backup = lambda request: False
    elif plugin == DREAM:
        module = select_module('seedream_nodes.py', plugin, classes)
        module.CONFIG_PATH = credential
        module._archive_reference = lambda data: None
    else:
        module = importlib.import_module(PACKAGE + '.nodes')
        if plugin == TTS:
            setup_tts(module, credential)
        else:
            module.CONFIG_JSON_PATH = credential
            module._load_env_value = lambda *keys: ''
            sys.modules[PACKAGE+'.api.image_generation']._archive_reference = lambda data: None
            if plugin == GPT:
                module._resolve_request_retries = lambda config: 0
                sys.modules[PACKAGE+'.api.fallback']._use_backup = lambda request: False
            else:
                module._load_legacy_config_value = lambda *keys: ''
                resolve = module._resolve_runtime_client_kwargs
                module._resolve_runtime_client_kwargs = lambda source=None: dict(
                    resolve(source), allow_paid_retry=False, result_path='')
    for name, loaded in tuple(sys.modules.items()):
        if name.startswith(PACKAGE+'.'):
            loaded.print = lambda *args, **kwargs: None
    return module


def inputs(plugin, credential_dir, task_dir):
    check(plugin in PLUGINS and PACKAGE not in sys.modules and os.geteuid() != 0)
    credentials, task = Path(credential_dir), Path(task_dir)
    for root in (SOURCE, credentials, task):
        check(root.is_absolute() and root.parent != root and root.resolve(strict=True) == root and root.is_dir())
        for other in (SOURCE, credentials, task):
            check(root not in other.parents)
    check(len({SOURCE, credentials, task}) == 3)
    check(SOURCE.stat().st_uid == 0 and os.statvfs(SOURCE).f_flag & os.ST_RDONLY)
    check(task.stat().st_uid == os.geteuid() and stat.S_IMODE(task.stat().st_mode) == 0o700)
    credential = credentials/'config.local.json'
    check(list(credentials.iterdir()) == [credential])
    meta = credential.lstat()
    check(stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1 and 0 < meta.st_size <= 1 << 20)
    # systemd may use a POSIX ACL with a read-only group mask (0440 root:root).
    # Accept it exclusively on the read-only systemd credential mount.
    mode = stat.S_IMODE(meta.st_mode)
    check(meta.st_uid in (0, os.geteuid()) and os.access(credential, os.R_OK))
    if mode == 0o440:
        check(meta.st_uid == 0 and meta.st_gid in (0, os.getegid()))
        check(os.statvfs(credentials).f_flag & os.ST_RDONLY and credentials.stat().st_uid == 0)
    else:
        check(mode in (0o400, 0o600))
    return credential, task


def load_registry(plugin, credential_dir, task_dir):
    try:
        credential, task = inputs(plugin, credential_dir, task_dir)
        logging.disable(logging.CRITICAL)
        sys.dont_write_bytecode = True
        os.umask(0o077)
        tempfile.tempdir = str(task)
        os.environ.update(TMPDIR=str(task), HOME=str(task))
        for key in ('VAPEUR_API_KEY', 'BAILIAN_API_KEY', 'DASHSCOPE_API_KEY', 'BAILIAN_BASE_URL'):
            os.environ.pop(key, None)
        dash = model_studio_host(plugin, credential)
        guard_http(plugin, oss_host(credential) if plugin in VIDEO else None, dash)
        names = {name: entry[0] for name, entry in METHODS.items() if
                 (plugin == LLM and name in {LLM+' '+suffix for suffix in (
                     'Claude','Gemini','Qwen Bailian','Bailian ASR','DeepSeek','GPT','Qwen')}) or
                 (plugin != LLM and name.startswith(plugin+' ')) or (plugin == TTS and name == 'MiniMaxTextToSpeech') or
                 (plugin == WAN and name in ('Wan 3.0 API Reference To Video','HappyWan Preview Reference To Video'))}
        check(names)
        module = setup(plugin, credential, set(names.values()))
        registry = {name: getattr(module, cls) for name, cls in names.items()}
        for name, cls in registry.items():
            check(cls.FUNCTION == FUNCTIONS.get(name,'generate') and callable(getattr(cls, cls.FUNCTION)))
        return registry
    except Exception:
        pass
    raise ValueError('Provider registry unavailable')
