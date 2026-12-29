"""Rebuild synthetic topology, then serialize locally in Edge. Never runs a prompt.

Use the same staged frontend and schema as browser_business_canvas.py. Set
AM_EXTENSION_STAGE and AM_SYNTHETIC_NODES to override the local test cache.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import tempfile

from aiohttp import web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

import browser_employee_canvas as lab
from monitor import canvas_extensions as ext
from tools.workflow_inventory import topology

TEMP=Path(tempfile.gettempdir())
CACHE=TEMP/'am114-extension-work'
ROOT=Path('D:/Comfyui-workflow/20261222短剧带货')
MEDIA={'LoadImage':('image','png'),'LoadAudio':('audio','wav'),'LoadVideo':('file','mp4')}
TEXT={'prompt':'Synthetic storyboard','value':'Synthetic storyboard','delimiter':'\n',
      'name':'virtual_person_group','description':'AIGC virtual person references','project_name':'ailookora','group_type':'AIGC',
      'group_id':'','source_url':'','output_dir':'ComfyUI-LLM-Agent','input_path':'','string_a':'','string_b':''}


def fields(registry,kind):
    groups=registry[kind]['input']
    return {**groups.get('required',{}),**groups.get('optional',{})}


def enums(spec):
    if isinstance(spec[0],list):
        return spec[0]
    if spec[0]=='COMBO' and len(spec)>1:
        return spec[1].get('options',[])
    return []


def fresh(data,registry):
    # Only topology and exact matches with trusted schema choices cross into Edge.
    graph=topology(data)
    assert not graph.get('definitions')
    count=0
    for original,node in zip(data['nodes'],graph['nodes'],strict=True):
        kind=node['type']
        specs=fields(registry,kind)
        for old,port in zip(original.get('inputs',[]),node['inputs'],strict=True):
            if old.get('widget') and port['name'] in specs:
                port['widget']={'name':port['name']}
        raw=original.get('widgets_values',[])
        if kind in MEDIA:
            count+=1
            values=[f'{count:032x}.'+MEDIA[kind][1]]
        elif kind=='MediaInput.Files':
            count+=1
            media='image' if count==1 else 'audio'
            extn={'image':'png','audio':'wav'}[media]
            values=[json.dumps(dict(version=1,items=[dict(kind=media,file=f'{count:032x}.'+extn)]))]
        else:
            values=[]
            for field,spec in specs.items():
                choices=enums(spec)
                i=len(values)
                if i>=len(raw):
                    break
                if choices:
                    values.append(next((x for x in choices if type(x)==type(raw[i]) and x==raw[i]),choices[0]))
                elif spec[0]=='STRING':
                    values.append(TEXT.get(field,''))
                elif spec[0]=='BOOLEAN':
                    values.append(raw[i] is True and field!='publish_to_oss')
                elif spec[0] in ('INT','FLOAT'):
                    values.append({'duration':3.0,'start_index':0.0,'max_agent_turns':20,'video_fps':1}.get(field,1))
        node['widgets_values']=values
    return graph


def project(output,graph,registry):
    assert set(output)=={str(n['id']) for n in graph['nodes']}
    known={str(n['id']):n['type'] for n in graph['nodes']}
    safe={}
    for key,node in output.items():
        kind=node['class_type']
        assert kind==known[key]
        specs=fields(registry,kind)
        inputs={}
        for name,value in node['inputs'].items():
            if isinstance(value,list):
                assert len(value)==2 and value[0] in known and type(value[1]) is int
                assert re.fullmatch(r'[\w.]+',name,re.ASCII)
            else:
                assert name in specs,(kind,name)
                if isinstance(value,str):
                    if name=='manifest':
                        json.loads(value)
                    elif kind in MEDIA:
                        assert re.fullmatch('[0-9a-f]{32}\\.(png|mp4|wav)',value)
                    else:
                        assert value in enums(specs[name]) or value in TEXT.values(),(kind,name)
                else:
                    assert type(value) in (bool,int,float) or value is None
            inputs[name]=value
        safe[key]=dict(class_type=kind,inputs=inputs)
    return safe


async def run(source):
    ext.ROOT=Path(os.getenv('AM_EXTENSION_STAGE',CACHE/'extensions-browser1')).resolve()
    ext.FRONT=Path(lab.distribution('comfyui-frontend-package').locate_file('comfyui_frontend_package/static')).resolve()
    registry=json.loads(Path(os.getenv('AM_SYNTHETIC_NODES',CACHE/'nodes9.json')).read_text('utf8'))
    lab.RESPONSES.update({'/api/object_info':registry,'/api/magicwrapper/prompts':{'items':[]}})
    dest=TEMP/'am114-drama-synthetic'
    dest.mkdir(exist_ok=True)
    assert dest.resolve().parent==TEMP.resolve() and not dest.is_symlink()
    items=[]
    for path in sorted(source.rglob('*.json')):
        match=re.search('(45|30|90|60)s',path.name,re.I)
        if match and not path.is_symlink():
            data=json.loads(path.read_text('utf-8-sig'))
            graph=fresh(data,registry)
            kinds={n['type'] for n in graph['nodes']}
            name=match.group(1)+'s-'+('media' if 'MediaInput.Files' in kinds else 'direct')+('-video' if 'LoadVideo' in kinds else '')
            items.append((name,graph))
    assert len({n for n,g in items})==len(items)==16

    @web.middleware
    async def routes(request,handler):
        if request.method!='GET':
            raise web.HTTPForbidden()
        response=ext.static(request.path)
        return response if response is not None else await handler(request)

    site=lab.mock_frontend()
    site.middlewares.append(routes)
    async with TestServer(site) as server, async_playwright() as pw:
        browser=await pw.chromium.launch(channel='msedge',headless=True)
        try:
            context=await browser.new_context(service_workers='block',locale='zh-CN')
            page=await context.new_page()
            await lab.check_canvas(page,str(server.make_url('/')))
            for name,graph in sorted(items,key=lambda x:(len(x[0]),x[0])):
                output=await page.evaluate('''async graph => {
                    const app=window.comfyAPI.app.app;
                    await app.loadGraphData(graph,true,true);
                    return (await app.graphToPrompt()).output;
                }''',graph)
                result=project(output,graph,registry)
                destination=dest/(name+'.json')
                assert not destination.is_symlink()
                destination.write_text(json.dumps(result,ensure_ascii=False,allow_nan=False),'utf8')
                print(name,len(result),flush=True)
        finally:
            await browser.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,default=ROOT)
    asyncio.run(run(parser.parse_args().source))
