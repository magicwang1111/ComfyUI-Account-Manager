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
    from .provider_methods import METHODS, FUNCTIONS
else:
    from provider_methods import METHODS, FUNCTIONS

SOURCE = Path('/provider/plugin')
PACKAGE = '_am114_provider'
GPT = 'ComfyUI-GPT-image'
LLM = 'ComfyUI-LLM'
BANANA = 'ComfyUI-Nanobanana'
DREAM = 'ComfyUI-Seedream'
TTS = 'ComfyUI-TTS'
PLUGINS = (GPT, LLM, BANANA, DREAM, TTS)
VAPEUR = 'api.vapeur.ai'
DASH = 'dashscope.aliyuncs.com'
UPLOAD = {'dashscope-instant.oss-cn-beijing.aliyuncs.com', 'dashscope-instant.oss-cn-hangzhou.aliyuncs.com'}
RESULT = {'dashscope-result-bj.oss-cn-beijing.aliyuncs.com', 'dashscope-result.oss-cn-beijing.aliyuncs.com'}


def check(ok):
    if not ok:
        raise ValueError('Provider policy denied')


def target(plugin, request):
    """Reject unreviewed HTTP operations, even those originating from responses."""
    url = request.url
    host, path, method = url.host, url.path, request.method
    check(url.scheme == 'https' and url.port in (443, None) and not url.userinfo and not url.fragment)
    check(request.headers.get('host') in (host, host+':443') and 'cookie' not in request.headers)
    if plugin == LLM and host in UPLOAD | RESULT:
        check(not {'authorization','x-api-key','x-goog-api-key'}.intersection(request.headers.keys()))
        check((host in UPLOAD and method == 'POST' and path == '/') or
              (host in RESULT and method == 'GET' and path.endswith('.json')))
        return
    if plugin == LLM and host == DASH and method == 'GET':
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
    elif plugin == LLM and host == DASH:
        check(path in ('/compatible-mode/v1/chat/completions', '/api/v1/services/audio/asr/transcription'))
    else:
        check(plugin == LLM and host == VAPEUR and (
            path in ('/v1/chat/completions','/v1/responses','/claude/v1/messages',
                     '/qwen/api/v1/services/aigc/multimodal-generation/generation') or
            re.fullmatch(r'/gemini/v1beta/models/[a-zA-Z0-9._-]+:generateContent', path)))


def guard_http(plugin):
    import httpx

    def options(kwargs):
        check(not any(kwargs.get(key) for key in ('proxy', 'proxies', 'mounts', 'transport', 'auth', 'event_hooks')))
        kwargs.update(trust_env=False, follow_redirects=False, verify=True)

    class Client(httpx.Client):
        def __init__(self, **kwargs):
            options(kwargs)
            super().__init__(**kwargs)

        def send(self, request, **kwargs):
            target(plugin, request)
            kwargs['follow_redirects'] = False
            return super().send(request, **kwargs)

    class AsyncClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            options(kwargs)
            super().__init__(**kwargs)

        async def send(self, request, **kwargs):
            target(plugin, request)
            kwargs['follow_redirects'] = False
            return await super().send(request, **kwargs)

    # Install before importing the plugin's client subclasses in this one-use process.
    httpx.Client, httpx.AsyncClient = Client, AsyncClient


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


def setup(plugin, credential, classes):
    package = ModuleType(PACKAGE)
    package.__path__ = [str(SOURCE/'py' if plugin in (GPT, BANANA) else SOURCE)]
    sys.modules[PACKAGE] = package
    if plugin == LLM:
        module = select_module('nodes.py', plugin, classes)
        llm = sys.modules[PACKAGE+'.llm']
        llm.CONFIG_PATH = credential
        load = llm.load_config
        llm.load_config = sys.modules[PACKAGE+'.bailian'].load_config = lambda: dict(load(), request_retries=0)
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
        guard_http(plugin)
        names = {name: entry[0] for name, entry in METHODS.items() if
                 name.startswith(plugin+' ') or (plugin == TTS and name == 'MiniMaxTextToSpeech')}
        check(names)
        module = setup(plugin, credential, set(names.values()))
        registry = {name: getattr(module, cls) for name, cls in names.items()}
        for name, cls in registry.items():
            check(cls.FUNCTION == FUNCTIONS.get(name,'generate') and callable(getattr(cls, cls.FUNCTION)))
        return registry
    except Exception:
        pass
    raise ValueError('Provider registry unavailable')
