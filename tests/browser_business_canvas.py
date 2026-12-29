"""Edge acceptance using only the explicit staging tree and synthetic loopback data."""
import json
import os
import subprocess
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright
import pytest

import browser_employee_canvas as lab
from monitor import canvas_extensions as ext, staff_114
from manual.staff_media_114 import PICK
from PIL import Image


@pytest.mark.asyncio
async def test_business(monkeypatch, tmp_path):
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

    sample=['synthetic.png','synthetic.mp4']
    if 'MediaInput.Files' in lab.RESPONSES['/api/object_info']:
        Image.new('RGBA',(448,256),(15,185,164,130)).save(tmp_path/sample[0])
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','testsrc2=s=480x272:r=24',
                        '-t','1','-c:v','libx264',str(tmp_path/sample[1])],check=True)

    @web.middleware
    async def routes(request, handler):
        if request.path=='/internal/files/input':
            return web.json_response(sample)
        if request.path=='/api/view' and request.query.get('type')=='input' and request.query.get('filename') in sample:
            return web.FileResponse(tmp_path/request.query['filename'])
        response = ext.static(request.path)
        if response is None:
            response = await handler(request)
        if not response.prepared:
            staff_114.editor_headers(response, request.path, True)
        return response

    monkeypatch.setitem(lab.RESPONSES, '/api/magicwrapper/prompts', {'items': []})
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
            required = {'AccountManager.UploadExperience', 'AM114.WorkflowMigration', 'ComfyUI.MagicWrapper.PromptSelect', 'MediaInput.Panel',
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
            if 'MediaInput.Files' in lab.RESPONSES['/api/object_info']:
                media=await page.evaluate(PICK,sample)
                assert media['image']==[448,256] and media['video'][:2]==[480,272]
                assert media['selected']==['image','video']
            if os.getenv('AM_WORKFLOW_INVENTORY'):
                assert os.getenv('AM_SYNTHETIC_NODES')
                await check_inventory(page, Path(os.environ['AM_WORKFLOW_INVENTORY']))
            assert not failures, failures
        finally:
            await browser.close()


async def check_inventory(page, directory):
    from collections import Counter
    from tools.workflow_inventory import inventory

    counts = Counter()
    backend = set(lab.RESPONSES['/api/object_info'])
    for graph in inventory(directory, counts, backend):
        result = await page.evaluate('''async data => {
            const {retireClients} = await import('/extensions/am114/migrate.js');
            const removed = retireClients(data);
            const subs = data.definitions?.subgraphs ?? [];
            const local = new Set(subs.map(sub => sub.id));
            const classes = new Set([data, ...subs].flatMap(g => g.nodes.map(n => n.type)));
            const unknown = [...classes].filter(k => !local.has(k) && !Object.hasOwn(LiteGraph.registered_node_types, k));
            if (unknown.length) return [removed, 'missing'];
            try {
                const app = window.comfyAPI.app.app;
                // The editor may insert widget slots before linked inputs. Match by port, not index.
                const ids = new Set(data.nodes.map(node => node.id));
                const valid = data.links.filter(([, from, , to]) => ids.has(from) && ids.has(to));
                const dangling = valid.length !== data.links.length;
                const edges = valid.map(([id, from, slot, to, input]) =>
                    [id, from, slot, to, data.nodes.find(n => n.id === to)?.inputs[input]?.name]);
                await app.loadGraphData(data, true, true);
                const graph = app.graph;
                const matches = data.nodes.every(n => graph.getNodeById(n.id)?.type === n.type);
                const intact = edges.every(([id, from, slot, to]) =>
                    graph.getNodeById(from)?.outputs?.[slot]?.links?.includes(id) &&
                    graph.getNodeById(to)?.inputs?.some(p => p.link === id));
                const sameNames = edges.every(([id, from, slot, to, name]) =>
                    graph.getNodeById(from)?.outputs?.[slot]?.links?.includes(id) &&
                    graph.getNodeById(to)?.inputs?.some(p => p.link === id && p.name === name));
                if (!matches) return [removed, 'placeholder'];
                if (!intact) return [removed, 'connections_changed'];
                if (!sameNames) return [removed, 'renamed_input'];
                return [removed, dangling ? 'source_dangling' : 'loaded'];
            } catch { return [removed, 'exception']; }
        }''', graph)
        removed, status = result
        counts[status] += 1
        if removed:
            counts['migrated_'+status] += 1
    print(json.dumps(counts, sort_keys=True))
    assert counts['loaded'] and not counts['exception'] and not counts['placeholder'], counts
