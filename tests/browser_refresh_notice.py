"""Run from the repository root with Playwright Chromium."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright, expect


def test_refresh_notice():
    script = Path('monitor/static/business/migrate.js').read_text(encoding='utf8')
    mode = 'normal'
    def route(r):
        path = r.request.url.split('/')[-1]
        if not path:
            return r.fulfill(content_type='text/html',body='<script type=module src="/migrate.js"></script>')
        if path == 'app.js':
            body = 'export const app={registerExtension:e=>e.setup?.()}'
        elif path == 'api.js':
            body = 'export const api=window.api=new EventTarget()'
        elif mode == 'expired':
            return r.fulfill(status=302,headers={'Location':'/login'})
        elif mode == 'offline':
            return r.abort()
        else:
            body = script.replace('const canvasRevision = ', "const canvasRevision = 'changed'; //") if mode == 'update' else script
        r.fulfill(content_type='application/javascript',body=body)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH'))
        page = browser.new_page()
        page.route('**/*',route)
        page.goto('https://canvas.test/')
        notice = page.locator('#am114-refresh')
        def event(name):
            page.evaluate('(name)=>api.dispatchEvent(new Event(name))',name)
        mode = 'offline'
        event('reconnecting')
        page.wait_for_timeout(150)
        expect(notice).to_have_count(0)
        mode = 'normal'
        event('reconnected')
        expect(notice).to_be_visible()
        event('reconnected')
        expect(notice).to_have_count(1)
        notice.locator('button').last.click()
        event('reconnected')
        expect(notice).to_have_count(0)
        page.reload()
        mode = 'update'
        event('reconnecting')
        expect(notice).to_be_visible()
        mode = 'normal'
        with page.expect_navigation():
            notice.locator('button').first.click()
        expect(notice).to_have_count(0)
        mode = 'expired'
        event('reconnecting')
        expect(notice).to_contain_text('\u91cd\u65b0\u767b\u5f55')
        browser.close()


if __name__ == '__main__':
    test_refresh_notice()


def test_diagnostic_card_and_advisory():
    script = Path('monitor/static/business/migrate.js').read_text(encoding='utf8')
    def route(r):
        path = r.request.url.split('/')[-1]
        if not path:
            return r.fulfill(content_type='text/html',body='<script type=module src="/migrate.js"></script>')
        if path=='app.js':
            body = '''export const app={registerExtension:e=>e.setup?.(), graph:{getNodeById:id=>({type:'Wan',id})},
                canvas:{centerOnNode:n=>window.focused=n.id}}'''
        elif path=='api.js':
            body = 'export const api=window.api=new EventTarget()'
        else:
            body = script
        r.fulfill(content_type='application/javascript',body=body)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH'))
        page = browser.new_page()
        page.route('**/*', route)
        page.goto('https://canvas.test/')
        values = page.evaluate('''async () => {
            const {inputWarning} = await import('/migrate.js');
            const node = {type:'Wan 3.0 API Reference To Video',inputs:[{name:'reference_video_1',link:5}],
                widgets:[{name:'duration',value:16}], getInputNode:()=>({type:'LoadVideo',widgets:[{name:'video-preview',element:{duration:358/24}}]})};
            const warning = inputWarning(node);
            node.widgets[0].value=15;
            const ok = inputWarning(node);
            node.widgets[0].value=16; node.getInputNode=()=>({type:'TrimVideo'});
            api.dispatchEvent(new CustomEvent('execution_error',{detail:{node_type:'Wan',node_id:'1',
                prompt_id:'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee',exception_message:'[AM114:wantotal] '+warning}}));
            return [warning,ok,inputWarning(node)];
        }''')
        assert '14.917' in values[0] and '15' in values[0] and values[1:]==['','']
        card = page.locator('#am114-task-help')
        expect(card).to_be_visible()
        card.locator('button').first.click()
        assert page.evaluate('window.focused')==1
        card.locator('button').last.click()
        expect(card).to_have_count(0)
        browser.close()
