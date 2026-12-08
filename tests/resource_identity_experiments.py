"""Copied sessionStorage, refresh and page identifiers in the isolated real frontend."""
import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urlparse
from playwright.async_api import async_playwright


async def run(args):
    if urlparse(args.url).hostname not in ('127.0.0.1','localhost') or urlparse(args.url).port in range(8180,8188):
        raise SystemExit('Only an isolated loopback sandbox is allowed')
    results=[]
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True,executable_path=args.browser)
        context=await browser.new_context()
        await context.route('**/*',lambda r:r.continue_() if urlparse(r.request.url).hostname in ('127.0.0.1','localhost') else r.abort())
        async def ready(page):
            await page.wait_for_function("()=>!!window.comfyAPI?.app?.app?.extensionManager?.workflow?.activeWorkflow",timeout=90000)
            await asyncio.sleep(12)
        async def snapshot(label):
            response=await context.request.get(args.url+'/__resource_test/state')
            data=await response.json();active=[p for p in data['pages'] if not p['stale']]
            results.append({'experiment':label,'counts':data['counts'],'pages':active})
            return active
        first=await context.new_page();await first.goto(args.url);await ready(first)
        before=await snapshot('identity_first_page');assert len(before)==1
        async with context.expect_page() as popup:await first.evaluate('()=>window.open(location.href,"_blank")')
        second=await popup.value;await ready(second)
        copied=await snapshot('identity_opener_copy')
        assert len(copied)==2
        assert len({p['page_id'] for p in copied})==2
        assert len({p['tab_id'] for p in copied})==2
        assert len({p['browser_id'] for p in copied})==1
        await second.close();await first.reload();await ready(first)
        refreshed=await snapshot('identity_refreshed')
        assert len(refreshed)==1
        assert refreshed[0]['page_id']!=before[0]['page_id']
        assert refreshed[0]['tab_id']==before[0]['tab_id']
        await first.close();await asyncio.sleep(30)
        await snapshot('identity_closed_30s')
        await browser.close()
    args.out.write_text(json.dumps(results,ensure_ascii=False,indent=2),encoding='utf-8')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url',default='http://127.0.0.1:8281')
    parser.add_argument('--browser',required=True)
    parser.add_argument('--out',type=Path,required=True)
    asyncio.run(run(parser.parse_args()))
