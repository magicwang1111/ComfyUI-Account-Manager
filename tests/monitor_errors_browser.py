"""Browser acceptance against a tools/monitor_demo.py sandbox only."""
import argparse
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


def run(base, directory, output, channel=None, executable=None):
    if urlsplit(base).hostname not in ('127.0.0.1', 'localhost'):
        raise ValueError('Only the local synthetic demo is allowed')
    accounts = json.loads((directory / 'users_db.json').read_text(encoding='utf-8'))
    if not accounts.get('demo-admin', {}).get('admin'):
        raise ValueError('Expected monitor_demo synthetic accounts')
    credentials = json.loads((directory / 'credentials.json').read_text(encoding='utf-8'))
    messages = {'error-ui-input': 'DataInspectionFailed: Green net check rejected media (input)',
                'error-ui-ip': 'FAILED: IPInfringementSuspect:',
                'error-ui-truncated': 'Incomplete API response model=gemini-nano-banana-3 HTTP 200 received 4843461 bytes, expected 4859845, missing 16384.',
                'error-ui-gemini': 'Gemini did not generate an image for this request.',
                'error-ui-unknown': 'Novel error <img src=x onerror=window.monitorErrorXss=1>'}
    now = time.time()
    with closing(sqlite3.connect(directory / 'scheduler.sqlite3')) as db:
        for prompt_id, message in messages.items():
            event = ['execution_error', {'exception_message': message + ' API_KEY=browser-private-marker',
                'exception_type': 'RuntimeError', 'node_id': '35', 'node_type': 'Gemini',
                'timestamp': now * 1000, 'prompt_id': prompt_id}]
            db.execute('''INSERT OR REPLACE INTO scheduler_jobs(prompt_id,owner_id,status,submitted_at,started_at,
                finished_at,ingress_port,worker_port,wait_round,error) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (prompt_id, 'demo-alice', 'failed', now-60, now-55, now, 8180, 8184, 0, json.dumps(event)))
        db.commit()
    output.mkdir(parents=True, exist_ok=True)
    errors = []
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=channel, executable_path=executable)
        page = browser.new_page(viewport={'width': 1512, 'height': 1100})
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.goto(base + '/login')
        page.locator('#username').fill(credentials['username'])
        page.locator('#password').fill(credentials['password'])
        page.locator('#login-submit').click()
        expect(page.locator('#demo-badge')).to_be_visible()
        for prompt_id, message in messages.items():
            message = message.replace('model=gemini-nano-banana-3', '[长标识已隐藏]')
            row = page.locator('#recent-jobs tbody tr').filter(has_text=prompt_id)
            expect(row).to_contain_text(message, timeout=15000)
            assert row.locator('.error-preview').evaluate("e => getComputedStyle(e).webkitLineClamp") == '2'
            row.get_by_text('查看详情 →', exact=True).click()
            expect(page.locator('.error-message')).to_have_text(message)
            assert page.locator('.error-message img').count() == 0
            assert page.evaluate('window.monitorErrorXss || 0') == 0
            # Observe the exact clipboard payload while exercising the HTTP fallback.
            page.evaluate("""() => {
                Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true});
                document.execCommand = command => {
                    if (command !== 'copy') return false;
                    window.copiedError = document.querySelector('textarea').value; return true;
                };
            }""")
            page.get_by_role('button', name='⧉ 复制错误消息', exact=True).click()
            assert page.evaluate('window.copiedError') == message
            page.screenshot(path=str(output / (prompt_id + '.png')), full_page=True)
            page.locator('#detail-close').click()
        page.locator('nav a[data-view=jobs]').click()
        page.locator('#jobs-filters input[name=prompt_id]').fill('error-ui-gemini')
        page.locator('#jobs-filters button[type=submit]').click()
        expect(page.locator('#jobs-table')).to_contain_text(messages['error-ui-gemini'])
        page.reload()
        expect(page.locator('#jobs-table')).to_contain_text(messages['error-ui-gemini'])
        assert 'browser-private-marker' not in page.locator('body').inner_text()
        page.locator('#jobs-table').screenshot(path=str(output / 'run-records.png'))
        page.locator('#jobs-filters input[name=prompt_id]').fill('')
        page.locator('#reason-filter').select_option('ip_infringement')
        page.locator('#jobs-filters button[type=submit]').click()
        expect(page.locator('#jobs-table')).to_contain_text('知识产权审核失败（疑似侵权）')
        expect(page.locator('#jobs-table tbody tr')).to_have_count(1)
        page.locator('#reason-filter').select_option('input_moderation')
        page.locator('#jobs-filters button[type=submit]').click()
        expect(page.locator('#jobs-table')).to_contain_text('输入内容审核未通过')
        expect(page.locator('#jobs-table tbody tr')).to_have_count(1)
        page.locator('#reason-filter').select_option('response_truncated')
        page.locator('#jobs-filters button[type=submit]').click()
        report = page.locator('#truncation-report')
        expect(report).to_be_visible()
        expect(report.locator('tbody td')).to_have_text(['gemini-nano-banana-3', '8184', '1'])
        page.locator('#reason-filter').select_option('')
        page.locator('#jobs-filters button[type=submit]').click()
        expect(report).to_be_hidden()
        assert errors == [], errors
        browser.close()
    result = {'passed': ['overview', 'run_records', 'details', 'unknown_error', 'copy_payload',
                         'two_line_preview', 'html_is_text', 'redaction', 'refresh', 'ip_filter', 'input_filter', 'truncation_report'], 'page_errors': errors}
    (output / 'result.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True)
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--channel', help='Use an installed browser, e.g. chrome or msedge')
    parser.add_argument('--executable')
    args = parser.parse_args()
    run(args.base, args.directory, args.output, args.channel, args.executable)
