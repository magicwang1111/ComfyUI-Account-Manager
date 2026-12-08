"""Launch real local ComfyUI with ONLY the diagnostic test extension, on loopback.

No production accounts/databases/plugins; POST /prompt is disabled. Keep the
temporary sandbox for inspection until this command exits.
"""
import argparse
import json
import os
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--comfy-root', type=Path, required=True)
    parser.add_argument('--python', required=True)
    parser.add_argument('--port', type=int, default=8280)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--media-preview', type=Path, help='Read-only copy of Wan previewVideo.js for isolated media tests')
    parser.add_argument('--http-keepalive-seconds', type=float,
                        help='Apply the reviewed core patch ONLY to an isolated server.py copy')
    args = parser.parse_args()
    if args.port in range(8180, 8188): parser.error('Never use production instance ports')
    root = args.directory.resolve()
    if root.exists() and any(root.iterdir()): parser.error('Use an empty isolated directory')
    root.mkdir(parents=True, exist_ok=True)
    plugin = root / 'custom_nodes' / 'resource_test'
    (plugin / 'web').mkdir(parents=True)
    (root / 'user').mkdir()
    (plugin / 'web/resourceMonitor.js').write_bytes((ROOT / 'web/js/resourceMonitor.js').read_bytes())
    if args.media_preview:
        (plugin / 'web/previewVideo.js').write_bytes(args.media_preview.read_bytes())
    bootstrap = '''
import sys, os, time, importlib.util
from pathlib import Path
sys.path.insert(0, REPO)
spec = importlib.util.spec_from_file_location('isolated_resource_support', Path(REPO) / 'tests/resource_test_support.py')
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
connection = support.connection
from aiohttp import web
from server import PromptServer
server = PromptServer.instance
@web.middleware
async def isolated_identity(request, handler):
    if request.method == 'POST' and request.path in ('/prompt', '/api/prompt'):
        raise web.HTTPForbidden(reason='Generation disabled in resource sandbox')
    request['user_id'] = 'sandbox-admin'
    request['user'] = 'sandbox-admin'
    return await handler(request)
server.app.middlewares.append(isolated_identity)
os.environ['AM_MONITOR_ENABLED'] = '1'
os.environ['AM_MONITOR_INTERVAL'] = '10'
os.environ['AM_MONITOR_DIR'] = str(Path(SANDBOX) / 'resource-monitor')
monitor = connection.install_monitor(server.app, server, PORT, Path(SANDBOX), lambda user: user == 'sandbox-admin')
async def state(request):
    return web.json_response(monitor.state())
server.app.router.add_get('/__resource_test/state', state)
NODE_CLASS_MAPPINGS = {}
WEB_DIRECTORY = './web'
'''.replace('REPO', repr(str(ROOT))).replace('SANDBOX', repr(str(root))).replace('PORT', str(args.port))
    if args.media_preview:
        bootstrap += '''
class TestPreview:
    @classmethod
    def INPUT_TYPES(cls): return {'required': {}}
    RETURN_TYPES = ()
    FUNCTION = 'disabled'
    CATEGORY = 'resource test'
    OUTPUT_NODE = True
    def disabled(self): raise RuntimeError('Generation is disabled')
NODE_CLASS_MAPPINGS = {'Wan 3.0 API Preview Video': TestPreview}
'''
    (plugin / '__init__.py').write_text(bootstrap, encoding='utf-8')
    command = [args.python, str(args.comfy_root / 'main.py'), '--cpu', '--listen', '127.0.0.1',
               '--port', str(args.port), '--base-directory', str(root), '--user-directory', str(root / 'user'),
               '--disable-all-custom-nodes', '--whitelist-custom-nodes', 'resource_test', '--disable-auto-launch']
    env = os.environ.copy()
    if args.http_keepalive_seconds is not None:
        if not 1 <= args.http_keepalive_seconds <= 86400: parser.error('keepalive must be 1..86400 seconds')
        shadow = root / 'isolated-core'
        shadow.mkdir()
        source = (args.comfy_root / 'server.py').read_bytes()
        (shadow / 'server.py').write_bytes(source)
        for name in ('default_workflow.json',):
            if (args.comfy_root / name).exists(): (shadow / name).write_bytes((args.comfy_root / name).read_bytes())
        subprocess.run(['git', 'apply', str(ROOT / 'docs/patches/comfyui-http-keepalive.patch')], cwd=shadow, check=True)
        launcher = root / 'launch-isolated-core.py'
        launcher.write_text('import runpy,sys\nsys.path[:0] = '+repr([str(shadow),str(args.comfy_root)])+
            '\nrunpy.run_path('+repr(str(args.comfy_root / 'main.py'))+', run_name="__main__")\n', encoding='utf-8')
        command[1] = str(launcher)
        env['COMFYUI_HTTP_KEEPALIVE_SECONDS'] = str(args.http_keepalive_seconds)
        print(json.dumps({'core_original_sha256':hashlib.sha256(source).hexdigest(),
                          'isolated_core':str(shadow),'keepalive_seconds':args.http_keepalive_seconds}), flush=True)
    print(json.dumps({'sandbox':str(root),'port':args.port,'generation':'disabled'}), flush=True)
    raise SystemExit(subprocess.call(command, cwd=args.comfy_root, env=env))


if __name__ == '__main__': main()
