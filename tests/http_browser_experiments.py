"""Real ComfyUI browser HTTP experiments against isolated generation-disabled sandboxes."""
import argparse
import asyncio
import json
from pathlib import Path
import time

from playwright.async_api import async_playwright


async def run(args):
    ports = [int(p) for p in args.ports.split(',')]
    if any(p not in range(8280,8290) for p in ports): raise ValueError('Only isolated 8280..8289 loopback ports')
    out = Path(args.output); out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('w', encoding='utf-8') as handle:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True, executable_path=args.browser)
            context = await browser.new_context()
            pages = {}
            async def emit(label):
                rows = []
                for port in ports:
                    response = await context.request.get(f'http://127.0.0.1:{port}/__resource_test/state')
                    state = await response.json()
                    rows.append({'port':port,'counts':state['counts'], 'http':state.get('http_summary'),
                        'routes':state.get('http',{}).get('routes'),
                        'pages':[{'workflow_count':p['workflow_count'],'stale':p['stale']} for p in state['pages']]})
                record = {'at':time.time(),'experiment':label,'instances':rows,
                          'control_requests':'one reusable Playwright API connection per port; included in HTTP counts'}
                handle.write(json.dumps(record)+'\n');handle.flush()
                print(json.dumps({'experiment':label,'ws':[r['counts']['ws_tracked'] for r in rows],
                    'http':[r['http']['observed_connections'] for r in rows]}), flush=True)
            async def open_page(port):
                page = await context.new_page()
                cdp = await context.new_cdp_session(page)
                await cdp.send('Network.enable')
                seen, ids, failures = [], set(), []
                def received(event):
                    if event['response']['url'].startswith(f'http://127.0.0.1:{port}/'):
                        seen.append(event['response']['status']); ids.add(event['response'].get('connectionId'))
                cdp.on('Network.responseReceived', received)
                cdp.on('Network.loadingFailed', lambda event:failures.append(event.get('errorText')))
                start = time.perf_counter()
                await page.goto(f'http://127.0.0.1:{port}', wait_until='domcontentloaded')
                await page.wait_for_function('()=>!!window.comfyAPI?.app?.app?.extensionManager?.workflow?.activeWorkflow', timeout=90000)
                await page.wait_for_function('()=>window.comfyAPI?.api?.api?.socket?.readyState===1', timeout=60000)
                await asyncio.sleep(3)
                handle.write(json.dumps({'experiment':'navigation','port':port,'ready_seconds':time.perf_counter()-start,
                    'responses':len(seen),'browser_connection_ids':len(ids),'failed_request_count':len(failures),
                    'http_error_count':sum(s>=400 for s in seen)})+'\n');handle.flush()
                pages[port] = page
                return page, cdp
            async def observe_close(label):
                previous = 0
                for seconds in (30,120,300):
                    await asyncio.sleep(seconds-previous)
                    await emit(f'{label}_{seconds}s')
                    previous = seconds
            try:
                await emit('baseline')
                page, cdp = await open_page(ports[0])
                for n in (1,5,10,20,30):
                    await page.evaluate('''async n=>{
                        const {app}=await import('/scripts/app.js'); const store=app.extensionManager.workflow;
                        while(store.openWorkflows.length<n){
                            const data={last_node_id:0,last_link_id:0,nodes:[],links:[],groups:[],config:{},extra:{},version:0.4};
                            const item=store.createTemporary('HTTP-test-'+store.openWorkflows.length+'.json',data);
                            await app.loadGraphData(data,true,true,item);
                        }
                    }''',n)
                    await asyncio.sleep(11)
                    await emit(f'one_page_workflows_{n}')
                await page.close(); pages.clear()
                await observe_close('one_page_closed')
                for port in ports: await open_page(port)
                await asyncio.sleep(11); await emit('three_ports_open')
                await pages.pop(ports[0]).close()
                await observe_close('target_port_closed_other_pages_open')
                page, cdp = await open_page(ports[0])
                await emit('reopened_warm')
                for force in (False,True):
                    await cdp.send('Page.reload', {'ignoreCache':force})
                    await page.wait_for_load_state('domcontentloaded')
                    await page.wait_for_function('()=>window.comfyAPI?.api?.api?.socket?.readyState===1', timeout=60000)
                    await asyncio.sleep(11)
                    await emit('forced_reload' if force else 'normal_reload')
                for page in list(pages.values()): await page.close()
                pages.clear()
                await observe_close('all_pages_closed')
            finally:
                await context.close(); await browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ports', default='8280,8281,8282')
    parser.add_argument('--browser', required=True)
    parser.add_argument('--output', default='outputs/http-browser.jsonl')
    asyncio.run(run(parser.parse_args()))
