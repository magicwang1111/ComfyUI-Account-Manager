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
        g=access.resource_gate
        now=g.clock()
        g.monitor_dir=Path(root)
        (Path(root)/'worker-8182.json').write_text(json.dumps(dict(at=now,port=8182,sqlite={
            'scheduler_store.heartbeat':dict(attempts=77,count60=12,count300=60,busy60=2,busy300=4,
                                             retried_ok=2,exhausted=0,wait_ms=dict(p95=3.25))})))
        g.metrics=dict(at=now,cpu=11,memory=18,busy=98.5,io_tier="critical",psi=13.5,load=3,queued=0,running=1,
                       idle=7,free=230,reserved=5,sampler_port=8184,device='sda')
        g.resource_recovery(g.metrics,g.config)
        g.metrics['protection']=g.trips.capture(g.metrics,g.config,gate.IO_BUSY,None,g.recovery)
        g.audit_prompt('a',dict(peer='127.0.0.1',port=8180,client='curl',bytes=1024,nodes=4,ms=10,status=200,prompt_id='test-job'))
        g.report={'trend':[[int(now),98.5,13.5,11]]}
        g.admit('a','download',{'route':'GET /view','port':8180,'source':'直连判定 · Bearer'})
        g.admit('a','download',{'route':'GET /view','port':8180,'source':'直连判定 · Bearer'})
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
                page.locator('[data-tab="direct"]').click()
                assert page.locator('#uploads').is_hidden()
                page.get_by_text('采样健康与数据库锁等待',exact=True).click()
                page.locator('#writer-list').get_by_text('scheduler_store.heartbeat').wait_for()
                assert '3.25' in page.locator('#writer-list').inner_text()
                page.locator('#writer-db').select_option('agent')
                assert 'scheduler_store' not in page.locator('#writer-list').inner_text()
                page.get_by_text('采样健康与数据库锁等待',exact=True).click()
                page.locator('#direct-denials button').first.click()
                assert '98.5%' in page.locator('#diagnosis').inner_text()
                assert '分钟聚合' in page.locator('#diagnosis').inner_text()
                assert '❌ 触发 · 磁盘忙碌' in page.locator('#diagnosis').inner_text()
                assert '✅ 正常 · CPU' in page.locator('#diagnosis').inner_text()
                assert page.locator('#diagnosis .fail').count()==2
                assert '严重压力' in page.locator('#diagnosis').inner_text()
                preview=page.evaluate('''checks({cpu:48,cpu_elapsed:2,running:4},{cpu:40,cpu_seconds:3,cpu_critical:65,running:4,sample_ttl:4},[['running',4,4]],1).textContent''')
                assert '🟡 观察中' in preview and '2 / 3 秒' in preview and '4 个 · 暂停 ≥ 4 个' in preview
                preview = page.evaluate('checks({busy:65,io_window:{observing:true,elevated:1,severe:1}},'
                                        '{busy:30,io_seconds:3,io_critical:60,sample_ttl:4},[],1).textContent')
                assert '🟡 观察中 · 磁盘忙碌' in preview and '85% 立即暂停' in preview
                assert page.evaluate('checks({},null,null,null).querySelectorAll(".unknown").length')==11
                assert page.locator('[name=recover]').input_value()=='20'
                page.locator('#direct-detail button').click()
                page.get_by_text('网页上传观察与账号保护',exact=True).click()
                page.locator('#web-usage input').first.fill('4')
                page.locator('#web-usage button').first.click()
                page.get_by_text('网页上传每 60 秒最多 4 次',exact=False).wait_for()
                page.reload()
                page.wait_for_function("document.querySelector('#web-usage input')?.value==='4'")
                page.locator('#direct-switch').click()
                page.get_by_text('恢复直连 API',exact=True).wait_for()
                assert page.locator('#direct-thresholds input').count()==19
                busy=page.locator('#direct-fields [name=busy]')
                busy.fill('31')
                assert not busy.evaluate('e=>e.checkValidity()')
                busy.fill('30')
                for field,value in {'web_uploads':7,'short_resume':23,'short_recover':4,'io_critical':62,'io_seconds':4,'io_resume':18,'cpu_seconds':2,'cpu_critical':68}.items():
                    page.locator(f'#direct-fields [name={field}]').fill(str(value))
                page.locator('#direct-fields [name=queued]').fill('2')
                page.locator('#direct-fields [name=sample_ttl]').fill('3')
                page.locator('#direct-fields [name="cpu"]').fill('45')
                page.get_by_text('保存资源配置').click()
                page.wait_for_function("document.querySelector('#direct-feedback').textContent === '已保存'")
                page.reload()
                page.wait_for_function("document.querySelector('#direct-fields [name=cpu]')?.value === '45'")
                page.get_by_text('账号开关、冷却与流量统计').click()
                page.locator('#direct-prompts').get_by_text('test-job').wait_for()
                page.locator('.api-permissions button').filter(has_text='提交 开').first.click()
                page.locator('.api-permissions button').filter(has_text='提交 关').first.wait_for()
                page.reload()
                page.get_by_text('账号开关、冷却与流量统计').click()
                page.locator('.api-permissions button').filter(has_text='提交 关').first.wait_for()
                page.locator('#direct-accounts button').filter(has_text='暂停').first.click()
                page.locator('#direct-accounts button').filter(has_text='恢复').first.wait_for()
                assert page.locator('[name=queued]').input_value()=='2'
                assert page.locator('[name=web_uploads]').input_value()=='7'
                assert page.locator('[name=short_resume]').input_value()=='23'
                assert page.locator('[name=short_recover]').input_value()=='4'
                assert page.locator('[name=cpu_seconds]').input_value()=='2'
                assert page.locator('[name=sample_ttl]').input_value()=='3'
                root=Path(__file__).resolve().parents[1]
                static=root/'monitor/static'
                origin=url.split('/am/')[0]
                page.route(origin+'/',lambda r:r.fulfill(path=static/'index.html'))
                page.route('**/static/*',lambda r:r.fulfill(path=static/r.request.url.split('/')[-1]))
                page.route('**/api/session',lambda r:r.fulfill(json={}))
                page.route('**/api/users?*',lambda r:r.fulfill(json={'items':[]}))
                page.route('**/api/administration',lambda r:r.continue_(url=url+'/config'))
                html=(root/'account-manager-web/administration.html').read_text('utf8')
                html=html.replace('</head>','<link rel="stylesheet" href="/static/workbench.css"><link rel="stylesheet" href="/static/embedded.css"><script src="/static/embedded.js" defer></script></head>')
                page.route('**/administration?embed=1&tab=direct',lambda r:r.fulfill(body=html,content_type='text/html'))
                page.route('**/uploads?embed=1',lambda r:r.fulfill(body=html,content_type='text/html'))
                page.route('**/api/uploads?*',lambda r:r.continue_(url=origin+'/am/uploads?'+r.request.url.split('?')[1]))
                page.goto(origin+'/#api-management')
                frame=page.frame_locator('#view-workbench iframe')
                frame.locator('#direct-thresholds [name=cpu]').wait_for()
                frame.get_by_text('磁盘性能与近 15 分钟趋势',exact=True).click()
                assert frame.locator('#disk-trend rect').count()==3
                frame.locator('#direct-channels').locator('..').locator('summary').click()
                frame.locator('#direct-isolation').locator('..').locator('summary').click()
                assert frame.locator('#uploads').is_hidden()
                assert frame.locator('#direct-capacity .card').count()==5
                assert 'undefined' not in frame.locator('#direct-capacity').inner_text()
                for width in (390,1280):
                    page.set_viewport_size({'width':width,'height':900})
                    assert frame.locator('#direct').evaluate('e=>e.scrollWidth<=e.clientWidth')
                    assert frame.locator('#direct-form').evaluate('e=>getComputedStyle(e).backgroundColor')=='rgb(255, 255, 255)'
                    if os.getenv('API_PREVIEW'):
                        frame.locator('#direct').evaluate('e=>window.scrollTo(0,0)')
                        page.screenshot(path=f"{os.environ['API_PREVIEW']}-{width}.png")
                        frame.locator('#direct-form').evaluate('e=>e.scrollIntoView()')
                        page.screenshot(path=f"{os.environ['API_PREVIEW']}-form-{width}.png")
                old=page.locator('#view-workbench iframe').element_handle().content_frame()
                page.locator('[data-view="uploads"]').first.click()
                frame.locator('#uploads').wait_for()
                assert old.is_detached() and frame.locator('#direct').is_hidden()
                page.locator('[data-view="api-management"]').first.click()
                frame.locator('#direct-thresholds [name=queued]').wait_for()
                task=dict(prompt_id='job42',owner_id='alice',status='running',request_source='web')
                port=dict(port=8184,connection='online',work_state='busy',prompt_id='job42',owner_id='alice',
                          ingress=dict(counts=dict(api=2,web=3,unknown=1),at=100,recent=[[99,'alice','api','upload']]))
                page.route('**/api/overview',lambda r:r.fulfill(json=dict(instances=[port],active_jobs=[task],
                    recent=[dict(task,status='completed',retry_source='api'),dict(task,prompt_id='old',request_source=None)])))
                page.route('**/api/series?*',lambda r:r.fulfill(json={}))
                page.route('**/api/jobs?*',lambda r:r.fulfill(json=dict(items=[task],total=1)))
                page.locator('[data-view="overview"]').first.click()
                card=page.locator('.instance-card').first
                card.get_by_text('直连 API 2',exact=True).wait_for()
                assert '网页授权 3' in card.inner_text() and '执行中' in card.inner_text()
                card.locator('summary').click()
                assert '上传' in card.inner_text()
                assert '最近重试' in page.locator('#recent-jobs').inner_text()
                assert '待确认' in page.locator('#recent-jobs').inner_text()
                if os.getenv('API_PREVIEW'):
                    page.locator('#overview-instances').screenshot(path=f"{os.environ['API_PREVIEW']}-sources.png")
                page.locator('[data-view="jobs"]').first.click()
                page.locator('#jobs-filters [name=request_source]').select_option('web')
                with page.expect_request('**/api/jobs?*request_source=web*'):
                    page.locator('#jobs-filters').evaluate('e=>e.requestSubmit()')
                page.locator('#jobs-table .source-web').first.wait_for()
                page.goto(url+'?tab=direct')
                page.locator('#direct-capacity .card').first.wait_for()
                page.evaluate("""async () => {
                    const data=await api('/am/admin/config');
                    data.direct.employee_pool=true;
                    data.direct.security={employee_inflight:2,employee_submit:true,programmatic_api_enabled:true,web_submit:true};
                    Object.assign(data.direct.config,{tasks:8,heavy:4,workers:4,enabled:1,prompt_enabled:0});
                    renderDirect(data,true);
                }""")
                text=page.locator('#direct-capacity').inner_text()
                for value in ('直连提交关闭','2 单','4 台','4 单','每人工作流提交间隔'):
                    assert value in text,text
                assert 'undefined' not in text and 'NaN' not in text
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
