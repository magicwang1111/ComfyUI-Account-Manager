"""Offline security-center UI check. Uses synthetic records and intercepts all requests."""
import argparse
from pathlib import Path
import time
from playwright.sync_api import sync_playwright


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chromium')
    args = parser.parse_args()
    static = Path(__file__).resolve().parents[1] / 'monitor/static'
    now = time.time()
    records = dict(accounts={'u': {'username': 'sample'}}, server_time=now,
                   policies={}, defaults={'mode': 'observe'}, devices=[], events=[], sessions=[],
                   counts=[], factors=[], invitations=[], bans=[], api_keys=[],
                   api_devices=[dict(uid='u', id='pc', fingerprint='a'*64, label='office', created=now)])
    errors, posts, prompts = [], [], []

    def route(r):
        if '/api/security?' in r.request.url:
            if r.request.method == 'POST':
                body = r.request.post_data_json
                posts.append(body)
                records['api_keys'] = [dict(body, id='sample-id', state='active', issued=now)]
                return r.fulfill(json={'secret': 'test-value'})
            return r.fulfill(json=records)
        name = r.request.url.rsplit('/', 1)[-1]
        if name in ('security.html', 'security.css', 'security.js'):
            return r.fulfill(path=static / name)
        r.abort()

    def dialog(d):
        prompts.append(d.default_value)
        d.accept('000000') if d.type == 'prompt' else d.accept()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chromium)
        page = browser.new_page(locale='zh-CN')
        page.set_default_timeout(4000)
        page.route('**/*', route)
        page.on('pageerror', lambda e: errors.append(str(e)))
        page.on('dialog', dialog)
        page.goto('https://sample.invalid/security.html')
        def click(text):
            page.get_by_role('button', name=text, exact=True).click()
        click('API 密钥')
        click('创建 API Key')
        page.get_by_label('密钥名称').fill('tool')
        page.locator('textarea').fill('192.0.2.1')
        page.get_by_label('8181').check()
        page.get_by_label('本人任务').check()
        click('确认保存')
        page.get_by_text('tool · ample-id').wait_for()
        assert posts[0]['ports'] == [8181] and posts[0]['scopes'] == ['jobs']
        assert posts[0]['expires'] is None and posts[0]['otp'] == '000000'
        assert prompts.count('test-value') == 1 and 'test-value' not in page.content()
        click('修改')
        assert page.get_by_label('8181').is_checked()
        click('取消')
        click('安全事件')
        click('查询')
        click('登录设备')
        assert not errors, errors
        browser.close()


if __name__ == '__main__':
    main()
