"""Check the installed ComfyUI canvas on a synthetic, ephemeral loopback site.

Run with pytest -s tests/browser_employee_canvas.py. Integration tests can instead
call check_canvas(page, origin) with their own disposable loopback login fixture.
Never submits a prompt or connects to a worker, employee site or external APIs.
"""
import os
from importlib.metadata import distribution
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright


FRONTEND = '1.62.3'
EMPTY_WORKFLOW = dict(last_node_id=0, last_link_id=0, nodes=[], links=[], groups=[],
                      config={}, extra={}, version=0.4)
RESPONSES = {
    '/api/users': dict(storage='server', migrated=True),
    '/api/settings': {'Comfy.Locale': 'zh', 'Comfy.InstalledVersion': FRONTEND,
                      'Comfy.TutorialCompleted': True},
    '/api/system_stats': dict(system=dict(comfyui_version='0.50.0', argv=[],
                                          required_frontend_version=FRONTEND), devices=[]),
    '/api/default_workflow': EMPTY_WORKFLOW,
    '/api/i18n': {}, '/api/features': {}, '/api/object_info': {}, '/api/global_subgraphs': {},
    '/api/experiment/models': [], '/api/extensions': [], '/api/userdata': [],
    '/api/userdata/comfy.templates.json': [], '/internal/files/input': [],
}


def mock_frontend():
    package = distribution('comfyui-frontend-package')
    assert package.version == FRONTEND, 'Review the route contract for the new frontend'
    root = Path(package.locate_file('comfyui_frontend_package/static')).resolve()
    app = web.Application()

    async def handler(request):
        path = request.path
        if path in ('/', '/materialdesignicons.min.css') or path.startswith(('/assets/', '/fonts/')):
            file = (root / (path[1:] or 'index.html')).resolve()
            if file.is_relative_to(root) and file.is_file():
                return web.FileResponse(file)
        if path in ('/user.css', '/api/userdata/user.css'):
            return web.Response(text='', content_type='text/css')
        if path in RESPONSES:
            return web.json_response(RESPONSES[path])
        if path == '/api/jobs':
            return web.json_response(dict(jobs=[], pagination=dict(offset=0, total=0, has_more=False,
                                     limit=int(request.query.get('limit', '200')))))
        if path == '/ws':
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            await socket.send_json(dict(type='status', data=dict(sid='demo', status=dict(
                exec_info=dict(queue_remaining=0)))))
            async for _ in socket:
                pass
            return socket
        raise web.HTTPNotFound()

    app.router.add_get('/{path:.*}', handler)
    return app


async def check_canvas(page, origin, screenshot=None):
    """Open the editor twice and verify visible canvas, workflow, WS and route results."""
    target = urlsplit(origin)
    if (target.hostname not in {'127.0.0.1', 'localhost'} or target.port is None
            or 8180 <= target.port <= 8191 or target.scheme not in ('http', 'https')
            or target.username is not None or target.path not in ('', '/') or target.query or target.fragment):
        raise ValueError('Use an ephemeral loopback test origin only')
    base = origin.rstrip('/') + '/'
    ws = base.replace('http', 'ws', 1) + 'ws'
    loaded, errors = set(), []

    async def route_http(route):
        if route.request.url.startswith(base):
            await route.continue_()
        else:
            await route.abort()

    async def route_ws(route):
        if route.url.split('?', 1)[0] == ws:
            route.connect_to_server()
        else:
            await route.close()

    def response(r):
        if not r.url.startswith(base):
            return
        path = urlsplit(r.url).path
        if r.status >= 400:
            errors.append((r.status, path))
        if not path.startswith(('/assets/', '/fonts/')):
            loaded.add((r.request.method, path))

    await page.route('**/*', route_http)
    await page.route_web_socket('**/*', route_ws)
    page.on('response', response)
    page.on('pageerror', lambda exc: errors.append(type(exc).__name__))
    for _ in range(2):
        loaded.clear()
        await page.goto(base, wait_until='domcontentloaded')
        await page.wait_for_function('''() => window.comfyAPI?.api?.api?.socket?.readyState === 1 &&
            !!window.comfyAPI?.app?.app?.extensionManager?.workflow?.activeWorkflow &&
            document.querySelector('#graph-canvas')?.width > 300 && !document.querySelector('#splash-loader')''',
            timeout=25000)
        await page.locator('#graph-canvas').wait_for(state='visible')
        await page.wait_for_load_state('networkidle', timeout=10000)
        assert not errors, errors
        assert {('GET', path) for path in ('/', '/api/users', '/api/settings', '/api/object_info',
                                           '/api/jobs', '/api/extensions')} <= loaded, sorted(loaded)
        assert not any(method != 'GET' for method, _ in loaded), sorted(loaded)
    if screenshot:
        await page.screenshot(path=screenshot)
    return sorted(loaded)


@pytest.mark.asyncio
async def test_canvas():
    async with TestServer(mock_frontend()) as server, async_playwright() as pw:
        browser = await pw.chromium.launch(channel=os.getenv('AM_BROWSER_CHANNEL', 'msedge'))
        try:
            context = await browser.new_context(service_workers='block', locale='zh-CN')
            seen = await check_canvas(await context.new_page(), str(server.make_url('/')),
                                      os.getenv('AM_CANVAS_SCREENSHOT'))
            print('Canvas ready:', seen)
        finally:
            await browser.close()
