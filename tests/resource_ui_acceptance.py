"""Browser acceptance against an isolated monitor_demo, with synthetic metrics."""
import argparse
import json
from pathlib import Path
import time
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright, expect
from monitor.connection_storage import MonitorStorage, atomic_json


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url',default='http://127.0.0.1:8291')
    parser.add_argument('--credentials',type=Path,required=True)
    parser.add_argument('--data',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--browser',required=True)
    args=parser.parse_args()
    if urlparse(args.url).hostname not in ('127.0.0.1','localhost'):raise SystemExit('Local demo only')
    credentials=json.loads(args.credentials.read_text(encoding='utf-8'))
    now=time.time();store=MonitorStorage(args.data,8180)
    for minute in range(60):
        at=now-(59-minute)*60
        resource={'fd_total':80+minute,'fd_soft':8192,'fd_ratio':(80+minute)/8192,
                  'fd_growth':{'3600':None},'tcp_directions':{'inbound':12,'outbound':5},
                  'fd_categories':{'socket':17,'video':3},'files_top10':[{'file':'synthetic.mp4','count':3}],
                  'started_at':now-7200,'uptime_seconds':7200}
        counts={'ws_tracked':5,'ws_registered':4,'pages_reported':4,'users_reported':1,'workflows_reported':30,
                'video_request_tasks':2,'audio_request_tasks':0,'websocket_open':minute,'websocket_closed':max(0,minute-5)}
        route={'requests':minute+1,'connections':1,'completed':minute+1,'last_request_at':at}
        http={'summary':{'observed_connections':1,'idle_http':1,'active_http':0,'streaming_http':0,'websocket':0,
                    'unknown_identity_connections':0,'shared_identity_connections':0,'effective_keepalive_timeouts':[3630],
                    'idle_distribution':{'1-5m':1},'closed_idle_distribution':{},'single_request_connections':0,
                    'totals':{'opened':minute+1,'closed':minute,'static_requests':minute+1}},
              'connections':[{'protocol':'http','connection_id':'synthetic-http','identity_confidence':'observed_single',
                    'authenticated_user_ids':['test'],'authenticated_usernames':['<img src=x onerror=alert(1)>'],
                    'connection_state':'idle_http','route_category_counts':{'javascript':minute+1},
                    'request_count':minute+1,'first_observed_at':now-100}],
              'routes':{'javascript':route},'user_routes':{'test':{'username':'<img src=x onerror=alert(1)>','routes':{'javascript':route}}}}
        store.write({'at':at,'instance_port':8180,'pid':123,'lifecycle':'synthetic:'+str(minute//30),
            'resource':resource,'resource_summary':resource,'counts':counts,'connections':[],
            'http':http,'http_summary':http['summary'],
            'pages':[{'authenticated_user_id':'test','authenticated_username':'<img src=x onerror=alert(1)>',
                'page_id':'synthetic-page','workflow_count':30,'video_count':2,'audio_count':0,'stale':False,
                'last_heartbeat_at':at,'ws_reconnect_count':2}], 'alerts':[]},[])
    atomic_json(args.data/'maintenance-8180.json',[{'at':now-1800,'instance_port':8180,'phase':'restart_verified'}])
    args.out.mkdir(parents=True,exist_ok=True)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True,executable_path=args.browser)
        page=browser.new_page(viewport={'width':1500,'height':1100})
        errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
        page.goto(args.url+'/login');page.locator('#username').fill(credentials['username']);page.locator('#password').fill(credentials['password'])
        page.locator('#login-submit').click();expect(page.locator('a[href="/resources"]')).to_be_visible()
        page.locator('a[href="/resources"]').click();expect(page.locator('#instances table tr')).to_have_count(9)
        expect(page.locator('#status')).to_contain_text('已更新')
        expect(page.locator('#users')).to_contain_text('<img src=x onerror=alert(1)>')
        assert page.locator('#users img').count()==0
        expect(page.locator('#http-routes')).to_contain_text('javascript')
        expect(page.locator('#http-instances')).to_contain_text('3630')
        page.locator('#http-user').select_option('test')
        expect(page.locator('#http-routes')).to_contain_text('javascript')
        assert page.locator('#http-user img').count()==0
        for metric in ('http_opened','http_closed','http_active','http_idle','static_requests','http_single','fd_minute_peak','http_old_idle'):
            page.locator('#metric').select_option(metric)
        page.locator('#users summary').first.click()
        page.screenshot(path=str(args.out/'resource-monitor.png'),full_page=True)
        for hours in ('24','168'):
            page.locator('#hours').select_option(hours);expect(page.locator('#status')).to_contain_text('已更新')
        assert not errors,errors
        (args.out/'result.json').write_text(json.dumps({'passed':['admin_navigation','eight_instances','xss_text_only','page_details','history_filters','http_routes','http_account_filter','http_trends','effective_keepalive'],'page_errors':errors}),encoding='utf-8')
        browser.close()


if __name__=='__main__':main()
