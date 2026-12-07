"""Opt-in real Chromium acceptance, against the isolated synthetic demo only."""
import argparse
import json
import sqlite3
import time
from pathlib import Path

from playwright.sync_api import sync_playwright, expect


def run(base, directory, output):
    credentials = json.loads((directory / 'credentials.json').read_text(encoding='utf-8'))
    output.mkdir(parents=True, exist_ok=True)
    errors, failures, steps = [], [], []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context(viewport={'width': 1512, 'height': 1100}, accept_downloads=True)
        page = context.new_page()
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('console', lambda msg: errors.append(msg.text) if msg.type == 'error' and
                '401' not in msg.text and '403' not in msg.text else None)
        page.on('response', lambda response: failures.append({'url': response.url, 'status': response.status})
                if response.status >= 500 else None)
        page.goto(base + '/login')
        page.screenshot(path=str(output/'01-login.png'), full_page=True)
        page.locator('#username').fill(credentials['username'])
        page.locator('#password').fill(credentials['password'])
        opened_at = time.perf_counter()
        page.locator('#login-submit').click()
        expect(page.locator('#demo-badge')).to_be_visible()
        expect(page.locator('#overview-instances .instance-card')).to_have_count(8)
        expect(page.locator('#recent-jobs tbody tr')).to_have_count(20)
        homepage_seconds = time.perf_counter() - opened_at
        page.screenshot(path=str(output/'02-overview.png'), full_page=True)
        page.locator('#recent-panel').screenshot(path=str(output/'03-recent.png'))
        steps.extend(['管理员登录', '服务器总览', '八实例状态', '近期20条记录'])
        # Internal HTTP has no async Clipboard API. Exercise the actual fallback
        # in a user click without changing any server/account state.
        page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true})")
        page.locator('#recent-jobs .copy-button').first.click()
        expect(page.locator('#toast')).to_have_text('已复制')
        assert page.locator('textarea').count() == 0
        steps.append('HTTP复制兼容')
        row = page.locator('#recent-jobs tbody tr').filter(has_text='demo-failure')
        row.get_by_text('查看详情 →', exact=True).click()
        expect(page.locator('#task-detail')).to_be_visible()
        expect(page.locator('#detail-content')).to_contain_text('API 请求受限')
        expect(page.locator('#detail-content')).to_contain_text('35')
        assert 'demo-private-marker' not in page.locator('body').inner_text()
        page.screenshot(path=str(output/'04-failure-detail.png'), full_page=True)
        # Observe real scheduled refresh while the task drawer remains open.
        before = page.locator('#last-updated').inner_text()
        page.wait_for_timeout(6500)
        assert page.locator('#last-updated').inner_text() != before
        expect(page.locator('#task-detail')).to_be_visible()
        steps.extend(['失败诊断与脱敏', '自动刷新保留详情'])
        page.locator('#detail-close').click()
        row.locator('.owner-link').click()
        expect(page.locator('#view-jobs')).to_be_visible()
        page.locator('#jobs-filters select[name=status]').select_option('failed')
        page.locator('#jobs-filters button[type=submit]').click()
        expect(page.locator('#jobs-filters select[name=owner_id]')).to_have_value('demo-alice')
        expect(page.locator('#jobs-table tbody tr').first).to_contain_text('失败')
        with page.expect_download() as download_event:
            page.locator('#jobs-export').click()
        download = download_event.value
        download.save_as(output/'filtered.csv')
        exported = (output/'filtered.csv').read_text(encoding='utf-8-sig')
        assert 'demo-alice' in exported and 'demo-private-marker' not in exported
        steps.extend(['点击归属账号追溯', '按用户筛选失败任务', '同筛选CSV导出'])
        page.locator('nav a[data-view=users]').click()
        expect(page.locator('#users-table')).to_contain_text('小许')
        page.screenshot(path=str(output/'05-users.png'), full_page=True)
        page.locator('nav a[data-view=trends]').click()
        expect(page.locator('#trends-charts svg')).to_have_count(13)
        page.locator('#trends-filters select[name=range]').select_option('7d')
        page.locator('#trends-filters select[name=grain]').select_option('day')
        page.locator('#trends-filters button[type=submit]').click()
        expect(page.locator('#trends-charts svg')).to_have_count(13)
        page.screenshot(path=str(output/'06-trends.png'), full_page=True)
        page.locator('#trends-filters select[name=range]').select_option('30d')
        page.locator('#trends-filters button[type=submit]').click()
        expect(page.locator('#trends-charts svg')).to_have_count(13)
        steps.extend(['无任务用户', '使用趋势', '7天/30天时间范围切换'])
        page.locator('nav a[data-view=instances]').click()
        expect(page.locator('#instances-detail tbody tr')).to_have_count(8)
        steps.append('实例详情与历史比例')
        # Task completion becomes visible within two source refresh intervals.
        completion = time.time()
        with sqlite3.connect(directory/'scheduler.sqlite3') as db:
            db.execute('''INSERT INTO scheduler_jobs(prompt_id,owner_id,ingress_port,worker_port,priority,
                       payload,status,submitted_at,started_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                       ('browser-latency-'+str(int(completion)), 'demo-alice', 8180, 8182, 0,
                        '{}', 'completed', completion-20, completion-18, completion))
        task_id = 'browser-latency-'+str(int(completion))
        page.locator('nav a[data-view=overview]').click()
        expect(page.locator('#recent-jobs')).to_contain_text(task_id, timeout=15000)
        latency = time.time()-completion
        steps.append('新增完成任务自动出现')
        page.set_viewport_size({'width': 1366, 'height': 768})
        page.screenshot(path=str(output/'07-laptop.png'), full_page=True)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        # The source is synthetic. Verify an adversarial account name is text,
        # without retaining it in the normal demo or its screenshots.
        account_path = directory/'users_db.json'
        original_accounts = account_path.read_bytes()
        try:
            records = json.loads(original_accounts)
            records['demo-xss'] = {'username': '<img src=x onerror="window.monitorXSS=1">',
                                   'password': records['demo-admin']['password']}
            account_path.write_text(json.dumps(records), encoding='utf-8')
            page.locator('nav a[data-view=users]').click()
            expect(page.locator('#users-table')).to_contain_text('window.monitorXSS')
            assert page.evaluate('window.monitorXSS === undefined')
            assert page.locator('#users-table img').count() == 0
            steps.append('用户名XSS以文本显示')
        finally:
            account_path.write_bytes(original_accounts)
        page.locator('#logout').click()
        expect(page.locator('#login-form')).to_be_visible()
        assert context.request.get(base+'/api/jobs').status == 401
        page.locator('#username').fill(credentials['ordinary_username'])
        page.locator('#password').fill(credentials['ordinary_password'])
        page.locator('#login-submit').click()
        expect(page.locator('#login-error')).to_be_visible()
        assert context.request.get(base+'/api/export.csv').status == 401
        steps.extend(['退出销毁会话', '普通用户拒绝访问'])
        browser.close()
    result = {'steps': steps, 'console_errors': errors, 'server_errors': failures,
              'login_to_homepage_seconds': round(homepage_seconds, 3),
              'completion_visible_seconds': round(latency, 3), 'passed': not errors and not failures}
    (output/'browser-results.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=True))
    assert result['passed']


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--base', default='http://127.0.0.1:8191')
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    run(args.base, args.directory, args.output)
