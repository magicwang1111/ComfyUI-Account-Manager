"""Offline synthetic workbench check. Run with Python and Playwright using Edge."""
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect

STATIC = Path(__file__).resolve().parents[1] / 'monitor' / 'static'


def check():
    registry = [dict(name='ImagePreview',display='图像预览',source='nodes',category='图像',output=True,mode='cpu'),
                dict(name='Integrated',display='云端合成',source='Sample',category='云端',output=True,mode='provider'),
                dict(name='Undetermined',display='未知示例',source='Sample',category='',output=False,mode='unknown'),
                dict(name='CloudSample',display='合成示例',source='Sample',category='云端',output=False,mode='gateway')]
    offline = False
    def route(req):
        url = urlsplit(req.request.url)
        if url.netloc != 'example.invalid':
            return req.abort()
        if url.path in ('/', '/nodes'):
            return req.fulfill(path=STATIC / ('index.html' if url.path == '/' else 'nodes.html'))
        if url.path.startswith('/static/'):
            return req.fulfill(path=STATIC / Path(url.path).name)
        if url.path == '/api/nodes':
            if offline:
                return req.fulfill(status=503,json={})
            return req.fulfill(json=dict(nodes=registry,legacy=False,generated_at=1700000000))
        return req.fulfill(json=dict(items=[],user={'username':'演示'},demo=True))

    with sync_playwright() as p:
        browser = p.chromium.launch(channel='msedge',headless=True)
        page = browser.new_page(viewport={'width':1280,'height':800})
        errors=[]
        page.on('pageerror',lambda e:errors.append(str(e)))
        page.route('**/*',route)
        page.goto('https://example.invalid/#nodes')
        frame = page.frame_locator('.workbench-frame')
        rows = frame.locator('tbody tr')
        expect(rows).to_have_count(4)
        expect(frame.locator('#cpu')).to_have_text('1')
        expect(frame.locator('#gateway')).to_have_text('1')
        expect(frame.locator('#provider')).to_have_text('1')
        expect(frame.locator('#total')).to_have_text('4')
        expect(frame.locator('#plugins')).to_have_text('2')
        expect(frame.locator('#notice')).to_contain_text('单独验证首单')
        expect(frame.locator('#notice')).to_contain_text('另有 1 个节点')
        frame.locator('#mode').select_option('provider')
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text('已接入独立服务')
        expect(rows).to_contain_text('云端合成')
        frame.locator('#mode').select_option('unknown')
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text('未知示例')
        frame.locator('#reset').click()
        frame.locator('#search').fill('image')
        expect(rows).to_have_count(1)
        frame.locator('#plugin').select_option('Sample')
        expect(frame.locator('#empty')).to_be_visible()
        frame.locator('#reset').click()
        frame.locator('#mode').select_option('gateway')
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text('合成示例')
        offline = True
        page.locator('#refresh-button').click()
        expect(frame.locator('#retry')).to_be_visible()
        offline = False
        frame.locator('#retry').click()
        expect(rows).to_have_count(4)
        assert not errors, errors
        browser.close()


if __name__ == '__main__':
    check()
