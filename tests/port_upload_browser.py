"""Real Chrome against two isolated ComfyUI resource_sandbox processes only."""
import argparse
import asyncio
import json
from pathlib import Path
import time
from urllib.parse import urlsplit

from playwright.async_api import async_playwright


async def run(args):
    steps=[]
    async with async_playwright() as p:
        browser=await p.chromium.launch(headless=True,executable_path=args.browser)
        context=await browser.new_context(viewport={'width':1440,'height':1000})
        await context.route('**/*',lambda route:route.continue_() if urlsplit(route.request.url).hostname in ('127.0.0.1','localhost') else route.abort())
        await context.add_cookies([{'name':'sandbox_account','value':'a','domain':'127.0.0.1','path':'/'}])
        reset=await context.request.post('http://127.0.0.1:8280/am/access',headers={'Origin':'http://127.0.0.1:8280','X-AM-Action':'1'},
                                         data={'action':'switch','release_ports':[8281]})
        assert reset.status==200
        page=await context.new_page();errors=[]
        page.on('pageerror',lambda e:errors.append(str(e)))
        await page.goto('http://127.0.0.1:8280/',wait_until='domcontentloaded')
        await page.wait_for_function('() => !!window.comfyAPI?.app?.app?.extensionManager?.workflow?.activeWorkflow',timeout=90000)
        await page.evaluate('''async()=>{
            const {app}=await import('/scripts/app.js');const store=app.extensionManager.workflow;
            for(let i=0;i<3;i++) {
                const graph={last_node_id:0,last_link_id:0,nodes:[],links:[],groups:[],config:{},extra:{},version:0.4};
                const item=store.createTemporary('access-test-'+i+'.json',graph);await app.loadGraphData(graph,true,true,item);
            }
        }''')
        steps.append({'step':'real_frontend_three_workflows','ok':True})
        second=await context.new_page();await second.goto('http://127.0.0.1:8280/')
        await second.wait_for_function('()=>!!window.comfyAPI?.app?.app',timeout=60000)
        await second.close()
        assert (await context.request.get('http://127.0.0.1:8280/')).status==200
        steps.append({'step':'same_port_multiple_pages_close_one','ok':True})
        denied=await context.new_page();requests=[];sockets=[]
        denied.on('request',lambda r:requests.append(r.url));denied.on('websocket',lambda s:sockets.append(s.url))
        response=await denied.goto('http://127.0.0.1:8281/')
        assert response.status==409
        await denied.get_by_role('button',name='切换至当前端口').wait_for()
        await denied.wait_for_timeout(1000)
        assert not sockets
        assert not any('/assets/' in u or '/extensions/' in u or '/scripts/' in u for u in requests),requests
        steps.append({'step':'shared_cookie_early_refusal','requests':list(requests),'websockets':list(sockets),'ok':True})
        denied.on('dialog',lambda d:d.accept())
        await denied.get_by_role('button',name='切换至当前端口').click()
        await denied.wait_for_function('()=>!!window.comfyAPI?.app?.app',timeout=60000)
        # Force one existing heartbeat instead of waiting the production 60 seconds.
        await page.evaluate('''async()=>{const {api}=await import('/scripts/api.js');await api.fetchApi('/am/access/heartbeat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({page_id:'manual-test'})});}''')
        await page.get_by_text('此端口已释放或达到访问上限。',exact=False).wait_for(timeout=15000)
        count_before=len(requests)
        await page.wait_for_timeout(1200)
        retained=await page.evaluate('window.comfyAPI.app.app.extensionManager.workflow.openWorkflows.length')
        assert retained>=3
        assert (await context.request.post('http://127.0.0.1:8280/prompt',data='{}')).status in (403,409)
        steps.append({'step':'switch_retains_old_workflows_and_stops_operations','retained_workflows':retained,'ok':True})
        # Existing core image handler, actual PNG, original input directory and asset handling.
        upload=await denied.evaluate('''async()=>{
            const {api}=await import('/scripts/api.js');
            const canvas=document.createElement('canvas');canvas.width=100;canvas.height=100;
            const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));
            const body=new FormData();body.append('image',blob,'acceptance.png');
            const response=await api.fetchApi('/upload/image',{method:'POST',body});
            return {status:response.status,id:response.headers.get('X-AM-Upload-ID'),body:await response.json()};
        }''')
        assert upload['status']==200 and upload['id'],upload
        steps.append({'step':'real_core_png_upload','response':upload,'ok':True})
        admin=await browser.new_context(viewport={'width':1440,'height':1000})
        await admin.add_cookies([{'name':'sandbox_account','value':'root','domain':'127.0.0.1','path':'/'}])
        admin_page=await admin.new_page();admin_page.on('pageerror',lambda e:errors.append(str(e)))
        await admin_page.goto('http://127.0.0.1:8281/am/admin')
        await admin_page.get_by_text('alice',exact=True).first.wait_for()
        await admin_page.screenshot(path=str(args.out.parent/'port-management.png'),full_page=True)
        await admin_page.get_by_role('button',name='素材上传监控',exact=True).click()
        await admin_page.wait_for_timeout(2500)
        await admin_page.locator('#history button').first.wait_for()
        await admin_page.locator('#history button').first.click()
        await admin_page.locator('#detail[open]').wait_for()
        await admin_page.screenshot(path=str(args.out.parent/'upload-detail.png'),full_page=True)
        steps.append({'step':'administrator_config_history_diagnosis_ui','ok':True})
        for port in (8280,8281): assert (await admin.request.get(f'http://127.0.0.1:{port}/')).status==200
        steps.append({'step':'administrator_all_ports','ok':True})
        await browser.close()
        args.out.write_text(json.dumps({'steps':steps,'page_errors':errors,'at':time.time()},ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({'steps':len(steps),'page_errors':errors},ensure_ascii=False))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--browser',required=True);parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args();args.out.parent.mkdir(parents=True,exist_ok=True);asyncio.run(run(args))
