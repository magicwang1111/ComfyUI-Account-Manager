"""Offline, synthetic employee and approver UI test."""
import argparse
from pathlib import Path
import time
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chromium')
    parser.add_argument('--screenshots', type=Path)
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    now = time.time()
    request = dict(state='none', name='alice', uid='u', port=8180, ip='192.0.2.10', enabled=True,
                   fingerprint='1'*64, certificate='1'*12, created=now, until=now+86400)
    records = dict(accounts={'u': {'username': 'alice'}}, server_time=now, policies={}, defaults={'mode':'observe'},
                   devices=[], events=[], sessions=[], counts=[], factors=[], invitations=[], bans=[],
                   api_keys=[], api_devices=[], api_requests=[])
    errors = []
    def route(r):
        url = r.request.url
        if url.endswith('/editor'):
            return r.fulfill(content_type='text/html', body='<nav data-testid="side-toolbar" class="side-tool-bar-container"></nav><div class="comfy-menu" hidden></div><script type="module" src="/apiApplication.js"></script>')
        if '/apply/' in url and url.rsplit('/',1)[-1].isdigit():
            return r.fulfill(path=ROOT/'monitor/static/apply.html')
        if url.endswith(('apiApplication.js','/apply/application.js')):
            return r.fulfill(path=ROOT/'web/js/apiApplication.js')
        if url.endswith(('/am/api-request','/request')):
            if r.request.method == 'POST':
                body = r.request.post_data_json
                assert body['otp']=='123456'
                if body['action']=='apply':
                    request.update(label=body['label'],scopes=body['scopes'],id='r',key_id='a'*24,state='pending')
                    records['api_requests']=[request]
                elif body['action']=='claim':
                    assert request['state']=='approved' and body['id']=='r'
                    request['state']='claimed'
                    records['api_keys']=[dict(id='a'*24,state='active',issued=now)]
                    return r.fulfill(json={'secret':'one-time-test-value'})
            return r.fulfill(json=request)
        if '/api/security?' in url:
            if r.request.method=='POST':
                body = r.request.post_data_json
                assert body['action']=='api_approve_request' and body['otp']=='654321'
                assert body['uid']=='u' and body['id']=='r' and 'submit' not in body['scopes']
                request.update(state='approved', scopes=body['scopes'])
                return r.fulfill(json={'ok':True})
            return r.fulfill(json=records)
        name = url.rsplit('/',1)[-1]
        if name in ('security.html','security.js','security.css'):
            return r.fulfill(path=ROOT/'monitor/static'/name)
        r.abort()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chromium)
        ctx = browser.new_context(locale='zh-CN')
        ctx.route('**/*', route)
        ctx.set_default_timeout(5000)
        # Allow test locators to inspect the isolated dialog DOM.
        ctx.add_init_script('''const attach=Element.prototype.attachShadow;
        Element.prototype.attachShadow=function(){return attach.call(this,{mode:'open'})}''')
        user, admin = ctx.new_page(), ctx.new_page()
        for page in (user, admin):
            page.on('pageerror',lambda e: errors.append(str(e)))
        admin.on('dialog',lambda d:d.accept('654321') if d.type=='prompt' else d.accept())
        def click(page,name):
            page.get_by_role('button',name=name,exact=True).click()
        request.update(certificate='',fingerprint='')
        for port in range(8180,8188):
            request.update(port=port,state='none')
            user.goto(f'http://172.16.4.220:{port}/editor')
            with ctx.expect_page() as opened:
                click(user,'申请 API')
            page = opened.value
            page.wait_for_url(f'https://172.16.4.220:8444/apply/{port}')
            page.get_by_text('已通过 HTTPS 连接',exact=False).wait_for()
            page.get_by_placeholder('例如 商品图助手').fill('内网工具')
            page.get_by_label('Google 动态码').fill('123456')
            click(page,'提交申请')
            page.get_by_text('待审批',exact=True).wait_for()
            request.update(state='claimed')
            click(page,'刷新状态')
            page.get_by_text('管理员已签发',exact=True).wait_for()
            assert not page.get_by_text('领取 API Key').count()
            page.close()
        records['api_requests']=[]
        request.update(port=8180,state='none',key_id='',certificate='1'*12,fingerprint='1'*64)
        user.goto('https://sample.invalid/editor')
        apply=user.locator('#am-api-apply')
        apply.wait_for(state='visible')
        box=apply.bounding_box()
        assert box['x'] > user.viewport_size['width'] * .8
        user.evaluate("document.querySelector('nav').outerHTML='<nav class=side-tool-bar-end></nav>'")
        user.locator('.side-tool-bar-end #am-api-apply').wait_for(state='visible')
        user.evaluate("document.querySelector('nav').remove()")
        apply.wait_for(state='visible')
        assert apply.count()==1
        click(user,'申请 API')
        user.get_by_placeholder('例如 商品图助手').fill('商品图助手')
        user.get_by_label('Google 动态码').fill('123456')
        if args.screenshots:
            user.locator('dialog').screenshot(path=args.screenshots/'request.png')
        click(user,'提交申请')
        identifier='am_live_'+'a'*24+'.••••'
        user.get_by_text(identifier,exact=True).wait_for()
        admin.goto('https://sample.invalid/security.html')
        click(admin,'API 申请')
        admin.get_by_text(identifier,exact=True).wait_for()
        if args.screenshots:
            admin.screenshot(path=args.screenshots/'review.png')
        click(admin,'审核')
        admin.get_by_label('提交任意工作流').uncheck()
        click(admin,'批准申请')
        admin.get_by_text('待领取',exact=False).last.wait_for()
        click(user,'刷新状态')
        user.get_by_label('Google 动态码').fill('123456')
        click(user,'领取 API Key')
        user.get_by_text('one-time-test-value').wait_for()
        click(user,'已保存，关闭')
        click(user,'申请 API')
        user.get_by_text('已领取',exact=True).wait_for()
        click(admin,'刷新列表')
        admin.get_by_text('已领取 / 有效').wait_for()
        admin.get_by_placeholder('账号、用途、Key 标识或 IP').fill('am_live_'+'a'*24)
        admin.get_by_text(identifier,exact=True).wait_for()
        assert 'one-time-test-value' not in admin.content() and not errors, errors
        browser.close()


if __name__=='__main__':
    main()
