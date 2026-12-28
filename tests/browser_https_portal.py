"""Offline Edge walkthrough for the 220 portal. All requests use local fixtures."""
import argparse
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument('--out', type=Path, required=True)
out = parser.parse_args().out
out.mkdir(exist_ok=True, parents=True)
base = 'https://172.16.4.220:8444'
state = dict(state='none', ip='192.0.2.18', name='test01', port=8180, certificate='', enabled=True,
             key_id='', scopes=[])
now = time.time()
key = dict(id='0123456789abcdef01234567', uid='u', managed=True, state='active', networks=[state['ip']],
           ports=[8180], created=now, issued=now, label='ComfyUI 8180', scopes=['jobs'])
admin = dict(server_time=now, accounts={'u': {'username':'test01'}}, defaults={}, policies={}, counts=[],
             api_keys=[key], api_devices=[], devices=[], factors=[], sessions=[], bans=[],
             api_requests=[dict(ip=state['ip'], key_id=key['id'], browser_id='1234abcd', platform='Windows / Edge')])


def local(route):
    url = route.request.url.split('?')[0]
    if url == base+'/apply/8180/request':
        if route.request.method == 'POST':
            assert route.request.post_data_json == {'action':'apply', 'otp':'000000'}
            state.update(state='claimed', key_id=key['id'], label=key['label'], scopes=['upload','submit','jobs','history','download'])
            return route.fulfill(json={'secret':'示例密钥（仅用于教程，无法调用）'})
        return route.fulfill(json=state)
    if url == base+'/api/security':
        return route.fulfill(json=admin)
    paths = {'/apply/8180':'monitor/static/apply.html','/apply/application.js':'web/js/apiApplication.js',
             '/':'monitor/static/security.html','/static/security.js':'monitor/static/security.js',
             '/static/security.css':'monitor/static/security.css'}
    if url.startswith(base) and url[len(base):] in paths:
        return route.fulfill(path=root/paths[url[len(base):]])
    route.abort()


with sync_playwright() as pw:
    browser = pw.chromium.launch(channel='msedge')
    ctx = browser.new_context(viewport={'width':1360,'height':820}, locale='zh-CN', service_workers='block')
    ctx.route('**/*',local)
    page = ctx.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.set_default_timeout(4000)
    page.add_init_script("const orig=Element.prototype.attachShadow;Element.prototype.attachShadow=function(){return orig.call(this,{mode:'open'})}")
    page.goto(base+'/apply/8180')
    box = page.locator('dialog input')
    box.wait_for()
    assert box.count() == 1
    page.locator('dialog').screenshot(path=out/'01-输入动态码.png')
    box.fill('000000')
    page.get_by_text('提交申请', exact=True).click()
    page.get_by_text('复制密钥', exact=True).wait_for()
    page.locator('dialog').screenshot(path=out/'02-自动签发.png')
    page.reload()
    page.get_by_text('已签发', exact=True).wait_for()
    assert not page.get_by_text('示例密钥').count()
    page.locator('dialog').screenshot(path=out/'03-再次查看.png')
    page.goto(base+'/#API%20%E7%94%B3%E8%AF%B7')
    page.get_by_text('查看完整密钥',exact=True).wait_for()
    assert not page.get_by_text('API 申请',exact=True).count()
    page.locator('article input').fill('1234abcd')
    page.get_by_text('管理',exact=True).click()
    page.get_by_text('返回全部密钥').click()
    page.screenshot(path=out/'04-管理员密钥列表.png')
    assert not errors, errors
    browser.close()
