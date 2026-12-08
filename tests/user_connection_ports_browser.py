"""UI-only regression fixtures; no ComfyUI, account, scheduler or network mutations."""
import argparse
import json
from pathlib import Path
import time
from urllib.parse import urlparse

from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]


def run(args):
    now=time.time()
    def page(key, stale=False, **extra):
        return {'page_id':key,'authenticated_user_id':'test-user','authenticated_username':'测试用户',
            'stale':stale,'last_heartbeat_at':now-(600 if stale else 1),'workflow_count':2,
            'video_count':1,'audio_count':0,**extra}
    def ws(key):
        return {'connection_id':key,'connection_type':'websocket','authenticated_user_id':'test-user',
                'authenticated_username':'测试用户','connected_at':now-100,'duration':100,'client_id':key}
    def http(key):
        return {'connection_id':key,'protocol':'http','connection_state':'idle_http',
            'authenticated_user_ids':['test-user'],'authenticated_usernames':['测试用户'],
            'identity_confidence':'observed_single','request_count':1,'route_category_counts':{'javascript':1},'first_observed_at':now-100}
    def instance(port,pages=(),connections=(),http_rows=(),stale=False):
        return {'instance_port':port,'stale':stale,'pages':list(pages),'connections':list(connections),
            'http':{'connections':list(http_rows),'summary':{},'routes':{},'user_routes':{}}}
    cases=[
        {'name':'four_ports_two_active_two_stale','rows':[instance(8180,[page('p0')]),instance(8181,[page('p1')]),
            instance(8182,[page('old2',True,workflow_count=99,video_count=99)]),instance(8183,[page('old3',True)])],
            'ports':'8180, 8181','pages':['p0','p1'],'history':['old2','old3'],'json':4,'video':2},
        {'name':'multiple_pages_one_port','rows':[instance(8180,[page('a'),page('b')])],
            'ports':'8180','pages':['a','b'],'history':[],'json':4,'video':2},
        {'name':'active_and_history_same_port','rows':[instance(8180,[page('active'),page('old',True)])],
            'ports':'8180','pages':['active'],'history':['old'],'json':2,'video':1},
        {'name':'expired_page_live_ws','rows':[instance(8182,[page('old',True)],[ws('live-ws')])],
            'ports':'无','pages':[],'history':['old'],'json':0,'video':0,'unknown':'8182','ws':'8182'},
        {'name':'http_only_no_page_no_ws','rows':[instance(8183,http_rows=[http('live-http')])],
            'ports':'无','pages':[],'history':[],'json':0,'video':0,'unknown':'8183','http':'8183'},
        {'name':'history_only','rows':[instance(8181,[page('old',True)])],
            'ports':'无','pages':[],'history':['old'],'json':0,'video':0},
        {'name':'refresh_new_document_old_heartbeat_not_double_counted','rows':[instance(8180,[
            page('old',browser_id='browser',tab_id='tab',page_loaded_at=now-200,last_heartbeat_at=now-100),
            page('new',browser_id='browser',tab_id='tab',page_loaded_at=now-50)])],
            'ports':'8180','pages':['new'],'history':['old'],'json':2,'video':1},
        {'name':'colliding_tab_id_older_document_still_reports','rows':[instance(8180,[
            page('older-live',browser_id='browser',tab_id='tab',page_loaded_at=now-200,last_heartbeat_at=now-1),
            page('newer-live',browser_id='browser',tab_id='tab',page_loaded_at=now-50)])],
            'ports':'8180','pages':['older-live','newer-live'],'history':[],'json':4,'video':2},
        {'name':'expired_instance_is_history_not_live','rows':[instance(8180,[page('old')],[ws('old-ws')],[http('old-http')],stale=True)],
            'ports':'无','pages':[],'history':['old'],'json':0,'video':0},
        {'name':'refresh_does_not_merge_different_ports','rows':[instance(8180,[page('left-port',browser_id='b',tab_id='t',page_loaded_at=now-200)]),
            instance(8181,[page('right-port',browser_id='b',tab_id='t',page_loaded_at=now-50)])],
            'ports':'8180, 8181','pages':['left-port','right-port'],'history':[],'json':4,'video':2},
    ]
    output=Path(args.out);output.mkdir(parents=True,exist_ok=True)
    results=[]
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True,executable_path=args.browser)
        tab=browser.new_page(viewport={'width':1450,'height':1000})
        current={'rows':[]};errors=[]
        tab.on('pageerror',lambda error:errors.append(str(error)))
        def response(route):
            path=urlparse(route.request.url).path
            if path=='/am/monitor/current':route.fulfill(json={'instances':current['rows']})
            elif path=='/am/monitor/history':route.fulfill(json={'samples':[],'maintenance':[]})
            else:
                name={'/am/monitor':'connections.html','/am/monitor/ui.js':'connections.js','/am/monitor/style.css':'connections.css'}.get(path)
                if not name:route.abort();return
                route.fulfill(path=str(ROOT/'monitor/static'/name))
        tab.route('http://127.0.0.1:8999/**',response)
        for case in cases:
            current['rows']=case['rows']
            tab.goto('http://127.0.0.1:8999/am/monitor')
            expect(tab.locator('#status')).to_contain_text('已更新')
            user=tab.locator('.user-entry').first
            expect(user.locator('.active-page-ports')).to_have_text('活跃页面端口：'+case['ports'])
            summary=user.locator(':scope > summary')
            expect(summary).to_contain_text(f'页面≈{len(case["pages"])} · JSON≈{case["json"]}')
            if case.get('unknown'):
                expect(summary).to_contain_text('仍有连接，页面状态未知：'+case['unknown'])
            else:expect(user.locator('.connection-page-unknown')).to_have_count(0)
            summary.click()
            actual=user.locator('.active-pages td:nth-child(2)').all_text_contents()
            historical=user.locator('.history-pages td:nth-child(2)').all_text_contents()
            assert sorted(actual)==sorted(case['pages']),(case['name'],actual)
            assert sorted(historical)==sorted(case['history']),(case['name'],historical)
            expect(user.locator('.active-media-elements')).to_have_text(f'活跃页面媒体元素≈ 视频 {case["video"]} / 音频 0')
            for old in user.locator('.page-history').all():
                assert old.get_attribute('open') is None
                old.locator(':scope > summary').click()
                expect(old).to_contain_text('最后心跳');expect(old).to_contain_text('距今')
                assert '已关闭' not in old.inner_text()
            if case.get('ws'):
                expect(user.locator('.ws-ports')).to_have_text('WebSocket 端口：'+case['ws'])
                expect(user.locator('.ws-connections th').first).to_have_text('端口')
            if case.get('http'):expect(user.locator('.http-ports')).to_have_text('HTTP 关联端口：'+case['http'])
            if case['name']=='active_and_history_same_port':
                expect(user.locator('.history-page-ports')).to_have_text('历史页面端口（不含活跃页面端口）：无')
            if case['name']=='four_ports_two_active_two_stale':tab.screenshot(path=str(output/'user-ports.png'),full_page=True)
            results.append({'case':case['name'],'passed':True})
        assert not errors,errors
        (output/'results.json').write_text(json.dumps({'cases':results,'page_errors':errors},ensure_ascii=False,indent=2),encoding='utf-8')
        browser.close()
    print(json.dumps({'passed':len(results),'page_errors':errors}))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--browser',required=True)
    parser.add_argument('--out',default='outputs/user-ports-ui')
    run(parser.parse_args())
