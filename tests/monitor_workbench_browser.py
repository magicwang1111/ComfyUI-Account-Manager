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
        await page.evaluate('window.navigationTest = true')
        await page.get_by_role('link',name='端口访问管理').click()
        await page.wait_for_url(data['url']+'#administration')
        panel=page.frame_locator('.workbench-frame')
        await panel.locator('#accounts select').first.wait_for()
        await panel.locator('#accounts select').first.select_option('2')
        await expect(panel.locator('#accounts tr').nth(1).locator('td').nth(2)).to_have_text('2')
        await page.screenshot(path=str(args.out.parent/'workbench-port-management.png'),full_page=True)
        await page.get_by_role('link',name='素材上传监控',exact=False).click()
        await page.wait_for_url(data['url']+'#uploads')
        await panel.locator('#history button').first.wait_for()
        await panel.locator('#history button').first.click()
        await panel.locator('#detail[open]').wait_for()
        await page.screenshot(path=str(args.out.parent/'workbench-upload-detail.png'),full_page=True)
        await page.get_by_role('link',name='资源与连接监控').click()
        await page.wait_for_url(data['url']+'#resources')
        await panel.locator('#refresh').wait_for()
        assert len(page.frames)==2 and await page.evaluate('window.navigationTest === true')
        await page.go_back()
        await page.wait_for_url(data['url']+'#uploads')
        await panel.locator('#history button').first.wait_for()
        await page.reload()
        await panel.locator('#history button').first.wait_for()
        for view in ('resources','administration','uploads'):
            await page.goto(data['url']+view)
            await page.wait_for_url(data['url']+'#'+view)
            await expect(page.locator('nav [aria-current="page"]')).to_have_attribute('data-view',view)
        await page.get_by_role('link',name='监控总览').click()
        await expect(page.locator('.workbench-frame')).to_have_count(0)
        assert not errors,errors
        args.out.write_text(json.dumps({'checks':['independent_monitor_login','same_origin_quota_write','upload_history','stage_diagnosis_dialog','persistent_sidebar','single_active_frame','browser_back','refresh_restores_view','legacy_links','leaving_unmounts_polling'],'page_errors':errors},ensure_ascii=False,indent=2))
        await browser.close()

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--info',type=Path,required=True)
    parser.add_argument('--browser',required=True);parser.add_argument('--out',type=Path,required=True)
    asyncio.run(run(parser.parse_args()))
