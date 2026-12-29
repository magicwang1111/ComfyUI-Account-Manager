"""Offline drama fixture replay through the actual employee dispatcher.

Run as am114mon against the isolated slot 9 with simulated providers ONLY:
AM114_ACCEPTANCE=1 PYTHONPATH=.:/opt/am114-monitor/deps python3 -B -s tests/check_drama_dispatch.py DIR
No browser, listening port, employee data, provider grants or remote requests.
The input directory must be the output of check_drama_canvas.py.
"""
import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import time
from unittest.mock import Mock
from urllib.parse import urlsplit
import uuid

import aiohttp
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from monitor.canvas_114 import dispatch
from monitor.canvas_business import clean_prompt

SOCK='/run/am114-canvas-9/editor.sock'
OWNER='9'*32
OTHER='a'*32
FFMPEG='/opt/am114-business/bin/ffmpeg'
POLICY=dict(web_view=True,web_upload=True,web_submit=True,web_history=True)
CASES=[f'{s}s-{mode}{video}' for video in ('','-video') for mode in ('direct','media') for s in (45,30,90,60)]
LOAD={'LoadImage':('image','png'),'LoadVideo':('file','mp4'),'LoadAudio':('audio','wav')}
AGENT='ComfyUI-LLM Qwen Agent'
GROUP='ComfyUI-Seedance Create Asset Group'
PREVIEW={'ComfyUI-Seedance Preview Video','Wan 3.0 API Preview Video'}
KNOWN=set(LOAD)|PREVIEW|{AGENT,GROUP,'TrimAudioDuration','PrimitiveStringMultiline','StringConcatenate',
    'PreviewAny','HappyWan Preview Reference To Video','ComfyUI-Seedance 2.5 Omni-to-Video',
    'ComfyUI-Seedance Upload Asset','ComfyUI-LLM Split Segments','ComfyUI-LLM Timestamp Concat',
    'MediaInput.Files','MediaInput.Bind','MediaInput.Merge','MediaInput.Collect'}


def require(ok,reason):
    if not ok:
        raise ValueError(reason)


def only_slot(event,args):
    if event=='socket.connect':
        sock,addr=args
        require(sock.family==socket.AF_UNIX and os.fsdecode(addr)==SOCK,'non-acceptance socket')
    elif event=='socket.getaddrinfo':
        raise ValueError('DNS not permitted')


def build(path,files):
    require(not path.is_symlink() and path.is_file() and path.stat().st_size<128*1024,'fixture')
    graph=json.loads(path.read_text('utf8'))
    require(isinstance(graph,dict) and 1<=len(graph)<=64,'size')
    seen={kind:0 for kind in LOAD}
    for node in graph.values():
        name=node['class_type']
        require(name in KNOWN and set(node)=={'inputs','class_type'},'unexpected class')
        fields=node['inputs']
        if name in LOAD:
            field,ext=LOAD[name]
            fields[field]=files[ext][seen[name]]
            seen[name]+=1
        elif name==AGENT:
            expected='短剧复刻（视频转提示词）' if path.stem.endswith('-video') else '短剧原创剧本'
            require(fields['skill_override']==expected,'skill enum')
            fields.update(output_dir='ComfyUI-LLM-Agent',max_agent_turns=20,publish_to_oss=False,input_path='')
        elif name==GROUP:
            fields.update(name='virtual_person_group',description='AIGC virtual person references',
                          project_name='ailookora',group_type='AIGC')
        elif name=='TrimAudioDuration':
            fields.update(start_index=0,duration=3)
        elif name=='PrimitiveStringMultiline':
            require(fields['value']=='Synthetic storyboard','unexpected prompt')
        elif name=='MediaInput.Files':
            kind=json.loads(fields['manifest'])['items'][0]['kind']
            require(kind in ('image','audio'),'unexpected media')
            fileset=files['png' if kind=='image' else 'wav']
            items=[dict(kind=kind,file=f,stage='both' if kind=='image' else 'generation') for f in fileset]
            fields['manifest']=json.dumps(dict(version=1,items=items))
    body={'prompt':graph,'client_id':'synthetic_'+uuid.uuid4().hex}
    clean_prompt(body)
    return body


async def call(path,body=None,*,kind=None,prompt_id=None,workspace=OWNER,denied=False,expected_sha=None):
    headers={}
    if kind:
        boundary=uuid.uuid4().hex
        extension,data=body
        payload=(f'--{boundary}\r\nContent-Disposition: form-data; name="{kind}"; filename="demo.{extension}"\r\n'
                 'Content-Type: application/octet-stream\r\n\r\n').encode()+data+f'\r\n--{boundary}--\r\n'.encode()
        headers['Content-Type']='multipart/form-data; boundary='+boundary
    elif body is not None:
        payload=json.dumps(body,ensure_ascii=False,allow_nan=False).encode('utf8')
        headers['Content-Type']='application/json'
    else:
        payload=b''
    headers['Content-Length']=str(len(payload))
    reader=aiohttp.StreamReader(Mock(_reading_paused=False),limit=8<<20)
    reader.feed_data(payload)
    reader.feed_eof()
    request=make_mocked_request('POST' if body is not None else 'GET',path,headers=headers,payload=reader)
    if prompt_id:
        request['canvas_prompt_id']=prompt_id
    response=await dispatch(request,SOCK,POLICY,None,business=True,workspace=workspace)
    if denied:
        require(workspace==OTHER and response.status in (403,404) and
                response.content_type=='application/json' and json.loads(response.body)=={'error':'media_request_failed'},
                'foreign media was not denied')
        return
    require(response.status==200,f'{path.split("?")[0]} status={response.status}')
    if path.startswith('/api/view?'):
        require(response.content_type=='video/mp4','unexpected preview type')
        digest=hashlib.sha256() if expected_sha else None
        header=b''
        size=0
        for item in request._payload_writer.write.call_args_list:
            chunk=item.args[0]
            size+=len(chunk)
            header+=chunk[:8-len(header)]
            if digest:
                digest.update(chunk)
        require(size==response.content_length and header[4:8]==b'ftyp','invalid video preview')
        if digest:
            require(digest.hexdigest()==expected_sha,'preview SHA-256 mismatch')
        return size
    require(response.content_type=='application/json','unexpected response format')
    return json.loads(response.body)


async def upload():
    sources={'png':('image',[(f'color=c={color}:s=512x512:d=1','-frames:v','1')
                             for color in ('blue','green','yellow','orange','purple','red')]),
             'wav':('audio',[(f'sine=frequency={hz}:duration=4','-ar','24000') for hz in (330,550)]),
             'mp4':('video',[('testsrc2=s=384x384:r=12:d=4','-c:v','libx264','-pix_fmt','yuv420p')])}
    files={}
    with tempfile.TemporaryDirectory() as tmp:
        for extension,(kind,recipes) in sources.items():
            files[extension]=[]
            for index,recipe in enumerate(recipes):
                dest=Path(tmp)/f'{index}.{extension}'
                subprocess.run([FFMPEG,'-nostdin','-v','error','-f','lavfi','-i',*recipe,'-threads','1',str(dest)],
                               check=True,timeout=30)
                data=await call('/api/upload/'+kind,(extension,dest.read_bytes()),kind=kind)
                require(re.fullmatch('[a-f0-9]{32}\\.'+extension,data['name']),'invalid upload')
                files[extension].append(data['name'])
    return files


async def check_inputs(files):
    names={name for group in files.values() for name in group}
    own=await call('/internal/files/input')
    foreign=await call('/internal/files/input',workspace=OTHER)
    require(isinstance(own,list) and names.issubset(own),'missing uploaded inputs')
    require(isinstance(foreign,list) and names.isdisjoint(foreign),'foreign input listing')
    for name in sorted(names):
        await call('/api/view?type=input&filename='+name,workspace=OTHER,denied=True)
    print('workspace input isolation passed',len(names),'files',flush=True)


async def execute(name,body,timeout,*,expected_sha=None,privacy=False):
    if '-media' in name:
        report=await call('/api/media-input/preflight',body)
        items=report['items']
        require(items and not any(row.get('status')=='error' for row in items),'media preflight')
    pid=str(uuid.uuid4())
    data=await call('/api/prompt',body,prompt_id=pid)
    require(data.get('prompt_id')==pid and not data.get('node_errors'),'prompt acceptance')
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        history=await call('/api/history/'+pid)
        if pid not in history:
            await asyncio.sleep(.25)
            continue
        entry=history[pid]
        info=entry['status']
        if info.get('status_str')!='success':
            for event,details in info.get('messages',[]):
                if event=='execution_error':
                    kind=details.get('node_type')
                    reason=details.get('exception_type','')
                    print(name,kind if kind in KNOWN else 'compiled node',reason if re.fullmatch(r'[A-Za-z_.]{1,90}',reason) else 'error')
            raise ValueError('execution failed')
        expected=sum(row['class_type'] in PREVIEW for row in body['prompt'].values())
        urls=[url for row in entry['outputs'].values() for url in row.get('video_url',[])]
        require(len(urls)==expected and expected>=1,'missing video preview')
        for url in urls:
            parsed=urlsplit(url)
            require(not parsed.scheme and not parsed.netloc and parsed.path=='/api/view' and parsed.query and not parsed.fragment,'nonlocal video')
            await call(url,expected_sha=expected_sha)
            if privacy:
                await call(url,workspace=OTHER,denied=True)
        if privacy:
            require(await call('/api/history/'+pid,workspace=OTHER)=={},'foreign prompt history')
            listing=await call('/api/history',workspace=OTHER)
            require(isinstance(listing,dict) and pid not in listing,'foreign history listing')
            print(name,'workspace preview and history isolation passed',flush=True)
        if expected_sha:
            print(name,'preview SHA-256 matched',flush=True)
        print(name,'passed',len(urls),'previews',flush=True)
        return
    raise TimeoutError('timeout; verify slot queue before retrying')


async def run(args):
    require(os.environ.get('AM114_ACCEPTANCE')=='1','AM114_ACCEPTANCE=1 required')
    sys.addaudithook(only_slot)
    cases=args.only or CASES
    files={ext:[f'{i:032x}.{ext}' for i in range(count)] for ext,count in [('png',6),('wav',2),('mp4',1)]}
    for name in cases:
        body=build(args.directory/(name+'.json'),files)
        if args.expect_preview_sha256 is not None:
            require(re.fullmatch('[a-f0-9]{64}',args.expect_preview_sha256),'invalid SHA-256')
            kinds=[node['class_type'] for node in body['prompt'].values()]
            require(kinds.count('HappyWan Preview Reference To Video')==1 and
                    [kind for kind in kinds if kind in PREVIEW]==['Wan 3.0 API Preview Video'],
                    'use --only with single-segment HappyWan cases for SHA-256')
    print('validated',len(cases),'synthetic prompts',flush=True)
    if args.validate_only:
        return
    require(Path(SOCK).is_socket() and not Path(SOCK).is_symlink(),'isolated canvas 9 unavailable')
    files=await upload()
    if args.check_privacy:
        await check_inputs(files)
    for name in cases:
        print(name,'starting',flush=True)
        await execute(name,build(args.directory/(name+'.json'),files),args.timeout,
                      expected_sha=args.expect_preview_sha256,privacy=args.check_privacy)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory',type=Path)
    parser.add_argument('--only',nargs='+',choices=CASES)
    parser.add_argument('--validate-only',action='store_true')
    parser.add_argument('--expect-preview-sha256',type=str.lower,metavar='HEX',
                        help='verify /api/view bytes for --only 45s-direct or other single-segment HappyWan cases')
    parser.add_argument('--check-privacy',action='store_true',
                        help='verify a second synthetic workspace cannot see the inputs, previews or history')
    parser.add_argument('--timeout',type=int,default=180)
    asyncio.run(run(parser.parse_args()))
