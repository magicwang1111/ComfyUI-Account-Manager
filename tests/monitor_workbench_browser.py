"""Real browser edits only synthetic accounts, using the standalone monitor session."""
import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit
from playwright.async_api import async_playwright, expect

async def run(args):
    data=json.loads(args.info.read_text());assert urlsplit(data['url']).hostname=='127.0.0.1'
    data['url']=data['url'].rstrip('/')+'/'
    errors=[]
    async with async_playwright() as p:
        browser=await p.chromium.launch(headless=True,executable_path=args.browser)
        page=await browser.new_page(viewport={'width':1440,'height':1000})
        page.on('pageerror',lambda error:errors.append(str(error)))
        await page.goto(data['url']+'login')
        await page.fill('#username',data['username']);await page.fill('#password',data['password'])
        await page.click('#login-submit');await page.wait_for_url(data['url'])
        await page.get_by_role('link',name='端口访问管理').click()
        await page.locator('#accounts select').first.wait_for()
        await page.locator('#accounts select').first.select_option('2')
        await expect(page.locator('#accounts tr').nth(1).locator('td').nth(2)).to_have_text('2')
        await page.screenshot(path=str(args.out.parent/'workbench-port-management.png'),full_page=True)
        await page.get_by_role('button',name='素材上传监控',exact=True).click()
        await page.locator('#history button').first.wait_for()
        await page.locator('#history button').first.click()
        await page.locator('#detail[open]').wait_for()
        await page.screenshot(path=str(args.out.parent/'workbench-upload-detail.png'),full_page=True)
        assert not errors,errors
        args.out.write_text(json.dumps({'checks':['independent_monitor_login','same_origin_quota_write','upload_history','stage_diagnosis_dialog'],'page_errors':errors},ensure_ascii=False,indent=2))
        await browser.close()

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--info',type=Path,required=True)
    parser.add_argument('--browser',required=True);parser.add_argument('--out',type=Path,required=True)
    asyncio.run(run(parser.parse_args()))
