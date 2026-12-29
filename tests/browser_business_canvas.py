"""Edge acceptance using only the explicit staging tree and synthetic loopback data."""
import json
import os
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright
import pytest

import browser_employee_canvas as lab
from monitor import canvas_extensions as ext


@pytest.mark.asyncio
async def test_business(monkeypatch):
    if not os.getenv('AM_EXTENSION_STAGE'):
        pytest.skip('Set AM_EXTENSION_STAGE to the isolated assets from stage_114_extensions.sh')
    monkeypatch.setattr(ext, 'ROOT', Path(os.environ['AM_EXTENSION_STAGE']).resolve())
    monkeypatch.setattr(ext, 'FRONT', Path(lab.distribution('comfyui-frontend-package').locate_file(
        'comfyui_frontend_package/static')).resolve())
    for path in [*ext.FILES, *ext.BUILTIN, *ext.extension_paths()]:
        assert ext.static(path) is not None
    assert ext.static('/extensions/rgthree-comfy/config.json') is None
    assert ext.static('/extensions/ComfyUI-MediaInput/../panel.js') is None
    if os.getenv('AM_SYNTHETIC_NODES'):
        fixture = json.loads(Path(os.environ['AM_SYNTHETIC_NODES']).read_text(encoding='utf8'))
        monkeypatch.setitem(lab.RESPONSES, '/api/object_info', fixture)

    @web.middleware
    async def routes(request, handler):
        response = ext.static(request.path)
        if response is None:
            response = await handler(request)
        if request.path == '/':
            response.headers['Content-Security-Policy'] = (
                "default-src 'self'; img-src 'self' data: blob:; worker-src 'self' blob:; "
                "connect-src 'self' blob:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; "
                "base-uri 'none'; form-action 'self'")
        return response

    app = lab.mock_frontend()
    app.middlewares.append(routes)
    async with TestServer(app) as server, async_playwright() as pw:
        browser = await pw.chromium.launch(channel=os.getenv('AM_BROWSER_CHANNEL', 'msedge'))
        try:
            context = await browser.new_context(service_workers='block', locale='zh-CN')
            page = await context.new_page()
            failures = []
            page.on('pageerror', lambda msg: failures.append(type(msg).__name__))
            seen = await lab.check_canvas(page, str(server.make_url('/')), os.getenv('AM_CANVAS_SCREENSHOT'))
            assert {('GET', path) for path in ext.extension_paths()} <= set(seen)
            imports = await page.evaluate('''async paths => {
                const failed = [];
                for (const path of paths) {
                    try { await import(path); } catch(e) { failed.push([path, e.name]); }
                }
                return failed;
            }''', ext.extension_paths())
            assert not imports, imports
            names = await page.evaluate('''() => Object.keys(LiteGraph.registered_node_types)''')
            expected = {'SetNode', 'GetNode', 'Label (rgthree)', 'Fast Groups Bypasser (rgthree)'}
            assert expected <= set(names), expected - set(names)
            registered = await page.evaluate('''() => window.comfyAPI.app.app.extensions.map(x => x.name)''')
            required = {'AM114.WorkflowMigration', 'ComfyUI.MagicWrapper.PromptSelect', 'MediaInput.Panel',
                        'ComfyUISeedance.Seedance25OmniDynamicInputs', 'Kling.Preview45', 'Wan3ApiVideoPreview',
                        'ComfyUI-Nanobanana.WorkflowMigration', 'KJNodes.SetNode', 'rgthree.FastGroupsBypasser'}
            assert required <= set(registered), required - set(registered)
            stats = await page.evaluate('''async () => {
                const {retireClients} = await import('/extensions/am114/migrate.js');
                const graph = {nodes:[
                    {id:1,type:'Client',outputs:[{type:'KLING_AI_API_CLIENT'}],widgets_values:['old_test_value']},
                    {id:2,type:'Image2Video',inputs:[{name:'client',link:1},{name:'image',link:2}]},
                    {id:3,type:'LoadImage',outputs:[{links:[2]}]},
                    {id:4,type:'KLingAI Preview Video'}],links:[[1,1,0,2,0,'CLIENT'],[2,3,0,2,1,'IMAGE']]};
                const count = retireClients(graph);
                return [count, retireClients(graph), graph.nodes[0].type, graph.nodes[0].inputs.length,
                        graph.nodes[2].type, graph.links.length, graph.links[0][4], JSON.stringify(graph).includes('old_test_value')];
            }''')
            assert stats == [1, 0, 'Comfyui-Kling-Wrapper Image2Video', 1,
                             'Comfyui-Kling-Wrapper Preview Video', 1, 0, False]
        finally:
            await browser.close()
