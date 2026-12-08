"""Actual Wan preview JS in a generation-disabled ComfyUI sandbox.

Does not change the installed Wan plugin or any user workflow. Synthetic files only.
"""
import argparse
import asyncio
import json
from pathlib import Path
import time
from urllib.parse import urlparse
from playwright.async_api import async_playwright


async def run(args):
    parsed=urlparse(args.url)
    if parsed.hostname not in ('localhost','127.0.0.1') or parsed.port in range(8180,8188): raise SystemExit('Isolated loopback port required')
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(headless=True,executable_path=args.browser)
        context=await browser.new_context()
        await context.route('**/*',lambda r:r.continue_() if urlparse(r.request.url).hostname in ('127.0.0.1','localhost') else r.abort())
        page=await context.new_page()
        errors=[]; page.on('pageerror',lambda e:errors.append(str(e)))
        await page.goto(args.url)
        await page.wait_for_function("()=>!!window.comfyAPI?.app?.app?.extensionManager?.workflow?.activeWorkflow",timeout=90000)
        async def sample(label,inspection=True):
            response=await context.request.get(args.url+'/__resource_test/state');state=await response.json()
            local=await page.evaluate('''()=>{
                const app=window.comfyAPI.app.app;
                return {workflow_count:app.extensionManager.workflow.openWorkflows.length,
                    active_videos:app.graph._nodes.flatMap(n=>n.imgs||[]).filter(x=>x instanceof HTMLVideoElement).length,
                    retained_videos:(window.testMedia||[]).map(v=>({connected:v.isConnected,paused:v.paused,networkState:v.networkState,readyState:v.readyState,currentTime:v.currentTime,hasSrc:!!v.getAttribute('src')}))};
            }''') if inspection else None
            row={'experiment':label,'at':time.time(),'counts':state['counts'],'local':local,'errors':errors[-5:]}
            with args.out.open('a',encoding='utf-8') as handle:handle.write(json.dumps(row)+'\n')
            print(json.dumps(row),flush=True)
        async def cooldown(label):
            await page.close()
            previous=0
            for seconds in (30,120,300):
                await asyncio.sleep(seconds-previous);await sample(f'{label}_closed_{seconds}s',False);previous=seconds
        await sample('B_baseline')
        for n in (1,5,10):
            await page.evaluate('''async n=>{
                const app=window.comfyAPI.app.app,store=app.extensionManager.workflow;
                window.testWorkflows ||= []; window.testMedia ||= [];
                while(window.testWorkflows.length<n){
                    const data={last_node_id:1,last_link_id:0,nodes:[{id:1,type:'Wan 3.0 API Preview Video',pos:[0,0],size:[768,768],flags:{},order:0,mode:0,inputs:[],outputs:[],properties:{},widgets_values:[]}],links:[],groups:[],config:{},extra:{},version:0.4};
                    data.last_node_id=2;
                    data.nodes.push({id:2,type:'LoadAudio',pos:[900,0],size:[300,200],flags:{},order:1,mode:0,inputs:[],outputs:[],properties:{},widgets_values:['synthetic.wav']});
                    const item=store.createTemporary('Media-test-'+window.testWorkflows.length+'.json',data);
                    await app.loadGraphData(data,true,true,item);
                    const node=app.graph._nodes[0]; node.images=['/view?filename=synthetic.mp4&type=input'];node.onDrawBackground();
                    await new Promise(r=>setTimeout(r,500));
                    window.testMedia.push(...(node.imgs||[]));window.testWorkflows.push(item);
                }
            }''',n)
            await asyncio.sleep(11);await sample(f'B_video_workflows_{n}')
        # The test deliberately holds video references for inspection. This proves cleanup
        # behavior, not garbage-collector liveness or the production size of a leak.
        await sample('C_baseline')
        await page.evaluate('''async()=>{
            const app=window.comfyAPI.app.app;
            for(let i=0;i<100;i++){
                await window.testWorkflows[i%window.testWorkflows.length].load();
                const node=app.graph._nodes[0];
                node.images=['/view?filename=synthetic.mp4&type=input&test='+i];node.onDrawBackground();
                await new Promise(r=>setTimeout(r,30));
            }
        }''')
        await asyncio.sleep(11);await sample('C_switch_100')
        await page.evaluate('''()=>{const app=window.comfyAPI.app.app;for(const node of [...app.graph._nodes])app.graph.remove(node)}''')
        await asyncio.sleep(2);await sample('C_nodes_removed')
        await cooldown('B_C')
        await browser.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url',default='http://127.0.0.1:8281')
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--browser',required=True)
    args=parser.parse_args();args.out.parent.mkdir(parents=True,exist_ok=True)
    asyncio.run(run(args))


if __name__=='__main__':main()
