"""Real Chrome/Chromium and real ComfyUI frontend, against tools/resource_sandbox.py.

Baseline and post-close samples at 30/120/300 seconds. Never visits production.
Run with a Python containing playwright; browser binary may be selected explicitly.
"""
import argparse
import asyncio
import json
from pathlib import Path
import time
from urllib.parse import urlparse
from playwright.async_api import async_playwright


async def run(args):
    parsed = urlparse(args.url)
    if parsed.hostname not in ('127.0.0.1', 'localhost') or parsed.port in range(8180,8188):
        raise SystemExit('Only the isolated loopback resource sandbox is allowed')
    args.out.parent.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True, executable_path=args.browser)
        context = await browser.new_context()
        await context.route('**/*', lambda route: route.continue_() if urlparse(route.request.url).hostname in ('127.0.0.1','localhost') else route.abort())
        async def state(label):
            response = await context.request.get(args.url + '/__resource_test/state')
            row = await response.json()
            result = {'experiment':label,'at':time.time(),'counts':row['counts'],
                      'pages':[{'page_id':p['page_id'],'tab_id':p['tab_id'],'workflow_count':p['workflow_count'],'stale':p['stale']} for p in row['pages']]}
            with args.out.open('a',encoding='utf-8') as handle: handle.write(json.dumps(result)+'\n')
            print(json.dumps(result),flush=True)
            return result
        async def open_page():
            page = await context.new_page()
            await page.goto(args.url, wait_until='domcontentloaded')
            await page.wait_for_function("() => !!window.comfyAPI?.app?.app",timeout=90000)
            await page.wait_for_function("() => !!window.comfyAPI?.app?.app?.extensionManager?.workflow?.activeWorkflow",timeout=90000)
            return page
        async def cooldown(label):
            for page in list(context.pages): await page.close()
            previous = 0
            for seconds in (30,120,300):
                await asyncio.sleep((seconds-previous)*args.cooldown_scale)
                await state(f'{label}_closed_{seconds}s' + ('' if args.cooldown_scale==1 else '_accelerated'))
                previous=seconds
        try:
            await state('A_baseline')
            page=await open_page()
            for n in (1,5,10,20,30):
                await page.evaluate('''async n => {
                    const {app}=await import('/scripts/app.js'); const store=app.extensionManager.workflow;
                    while(store.openWorkflows.length<n) {
                        const data={last_node_id:0,last_link_id:0,nodes:[],links:[],groups:[],config:{},extra:{},version:0.4};
                        const item=store.createTemporary('Resource-test-'+store.openWorkflows.length+'.json',data);
                        await app.loadGraphData(data,true,true,item);
                    }
                }''',n)
                await asyncio.sleep(11)
                await state(f'A_workflows_{n}')
            await cooldown('A')
            await state('D_baseline')
            for n in (1,5,10,20):
                while len(context.pages)<n: await open_page()
                await asyncio.sleep(11)
                await state(f'D_pages_{n}')
            await cooldown('D')
            await state('E_baseline')
            page=await open_page()
            async with context.expect_page() as popup:
                await page.evaluate('()=>window.open(location.href,"_blank")')
            duplicated=await popup.value
            await duplicated.wait_for_function("()=>!!window.comfyAPI?.app?.app?.extensionManager?.workflow?.activeWorkflow",timeout=90000)
            await asyncio.sleep(11)
            await state('E_opener_copied_session_storage')
            await duplicated.close()
            session=await context.new_cdp_session(page)
            for i in range(100):
                await session.send('Page.reload',{'ignoreCache':i%2==1})
                await page.wait_for_load_state('domcontentloaded')
                await page.wait_for_function("() => !!window.comfyAPI?.api?.api",timeout=90000)
                await page.wait_for_function("()=>window.comfyAPI?.api?.api?.socket?.readyState===1",timeout=60000)
                if (i+1)%20==0: await state(f'E_refresh_{i+1}')
            await cooldown('E')
            await state('F_baseline')
            page=await open_page()
            await context.set_offline(True)
            await asyncio.sleep(5)
            await state('F_chromium_offline')
            await context.set_offline(False)
            await asyncio.sleep(15)
            await state('F_chromium_online')
            await cooldown('F_G')
        finally:
            await browser.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url',default='http://127.0.0.1:8280')
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--browser')
    parser.add_argument('--cooldown-scale',type=float,default=1,help='Use 1 for required real recovery intervals')
    args=parser.parse_args()
    asyncio.run(run(args))


if __name__=='__main__':main()
