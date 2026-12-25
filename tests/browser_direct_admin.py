"""Local-only smoke test. Run with Playwright Python and --server-python pointing to ComfyUI."""
import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


async def serve():
    from test_port_upload import make_app, token, TestServer, module
    gate = module('utils.direct_gate','utils/direct_gate.py')
    with tempfile.TemporaryDirectory() as root:
        app, access, _ = make_app(root)
        access.resource_gate = gate.ResourceGate(access.store, None, root)
        access.resource_gate.initialize()
        async with TestServer(app) as server:
            print(json.dumps([str(server.make_url('/am/admin')), token('root')]), flush=True)
            await asyncio.to_thread(sys.stdin.readline)


def check(args):
    from playwright.sync_api import sync_playwright
    with subprocess.Popen([args.server_python,'-X','utf8',str(Path(__file__).resolve()),'--serve'],
                          stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as proc:
        try:
            url, jwt = json.loads(proc.stdout.readline())
            with sync_playwright() as driver:
                browser = driver.chromium.launch(executable_path=os.getenv('CHROME_PATH'), headless=True)
                page = browser.new_page()
                page.context.add_cookies([dict(name='jwt_token',url=url.split('/am/')[0],value=jwt)])
                errors = []
                page.on('pageerror',lambda e:errors.append(str(e)))
                page.set_default_timeout(5000)
                page.goto(url)
                page.locator('[data-tab="uploads"]').click()
                page.locator('#direct-switch').click()
                page.get_by_text('恢复直连 API',exact=True).wait_for()
                page.get_by_text('资源阈值和共享通道').click()
                page.locator('#direct-fields [name="cpu"]').fill('45')
                page.get_by_text('保存资源配置').click()
                page.wait_for_function("document.querySelector('#direct-feedback').textContent === '已保存'")
                page.reload()
                page.locator('[data-tab="uploads"]').click()
                page.wait_for_function("document.querySelector('#direct-fields [name=cpu]')?.value === '45'")
                page.get_by_text('账号开关、冷却与流量统计').click()
                page.locator('#direct-accounts button').filter(has_text='暂停').first.click()
                page.locator('#direct-accounts button').filter(has_text='恢复').first.wait_for()
                assert not errors,errors
                print('PASS admin pause, persistent thresholds, account switch')
                browser.close()
        finally:
            proc.stdin.write('\n')
            proc.stdin.flush()


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--serve',action='store_true')
    parser.add_argument('--server-python',default=sys.executable)
    args=parser.parse_args()
    if args.serve:
        asyncio.run(serve())
    else:
        check(args)
