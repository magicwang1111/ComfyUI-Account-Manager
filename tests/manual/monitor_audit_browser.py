"""Offline browser check of monitor audit navigation with synthetic API responses."""
import argparse
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect

STATIC = Path(__file__).resolve().parents[2]/'monitor'/'static'


def check(executable=None, output=None):
    job = dict(prompt_id='demo-task', status='failed', username='demo', owner_id='demo', summary='请求失败')
    rows = []
    def route(request):
        path = urlsplit(request.request.url).path
        if path in ('/', '/static/app.js', '/static/app.css'):
            request.fulfill(path=STATIC/('index.html' if path=='/' else Path(path).name))
        elif path == '/api/jobs/demo-task':
            request.fulfill(json=dict(job,provider_audit=rows))
        elif path == '/api/jobs':
            request.fulfill(json=dict(items=[job],total=1))
        else:
            request.fulfill(json={'items':[]})
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=executable)
        page = browser.new_page(viewport={'width':1366,'height':850})
        page.set_default_timeout(4000)
        page.route('**/*',route)
        page.goto('https://monitor.invalid/#jobs?range=all&prompt_id=demo-task')
        link = page.get_by_role('button',name='任务详情 · API 审计',exact=True)
        expect(link).to_be_in_viewport()
        if output:
            page.screenshot(path=str(output/'entry.png'))
        link.click()
        expect(page.get_by_text('此任务暂无供应商审计记录',exact=False)).to_be_in_viewport()
        if output:
            page.screenshot(path=str(output/'detail.png'))
        page.locator('#detail-close').click()
        rows.extend(dict(node='4',provider='kling',http=400,method='POST',code='1301',reason='内容安全限制',request_id=f'r{i}') for i in range(4))
        link.click()
        expect(page.get_by_text('Request ID r0')).to_be_visible()
        expect(page.get_by_text('Request ID r3')).not_to_be_visible()
        page.get_by_text('查看其余 1 条调用记录').click()
        expect(page.get_by_text('Request ID r3')).to_be_visible()
        browser.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--executable')
    parser.add_argument('--output',type=Path)
    args=parser.parse_args()
    check(args.executable,args.output)
