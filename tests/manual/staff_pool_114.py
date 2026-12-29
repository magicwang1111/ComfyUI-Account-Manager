"""Opt-in paid 114 acceptance in an interactive employee page. Do not export browser credentials."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import time
import uuid

ORIGIN = 'https://172.16.4.114'
PROMPT = ('固定机位正面竖屏，奶油色的柔光摄影棚里六颗亮面彩球按黄、红、绿、蓝、粉、紫从左到右依次弹跳，像波浪一样一颗接一颗。'
          '球在各自位置垂直弹起，再自然落地，着地略压扁，阴影随高度变淡。保持六颗球的位置、颜色和白色高光，全程同一个镜头，简洁留白，无人物无文字。')


def node(kind, **fields):
    return dict(class_type=kind,inputs=fields)


def graphs(image, video):
    v = node('LoadVideo',file=video)
    im = node('LoadImage',image=image)
    def preview(prefix):
        return node(prefix+' Preview Video',video_url=['20',0])
    return {
        'Seedance':{'1':v,'20':node('ComfyUI-Seedance 2.5 Omni-to-Video',prompt=PROMPT,
            model='doubao-seedance-2-5-flash-261115',omni_reference_task_type='reference',resolution='480p',
            ratio='9:16',duration='4',generate_audio='关闭',watermark=False,video_01=['1',0]),
            '21':preview('ComfyUI-Seedance')},
        'Kling':{'2':im,'20':node('Comfyui-Kling-Wrapper Kling 4.5 Image2Video',prompt=PROMPT,resolution='480p',
            duration='3',prompt_mode='director',first_frame=['2',0],watermark=False),
            '21':preview('Comfyui-Kling-Wrapper')},
        'Wan':{'1':v,'20':node('Wan 3.0 API Reference To Video',prompt=PROMPT,reference_video_1=['1',0],
            model_version='3.0',resolution='480P',aspect_ratio='9:16',duration=3,audio_generation='Disabled',
            super_resolution='Disabled',enhance_prompt='Disabled',seed=17041),'21':preview('Wan 3.0 API')},
        'HappyWan':{'1':v,'2':im,'16':node('ComfyUI-LLM Qwen Agent',
            prompt='仅返回一段可以直接传给HappyWan的两秒竖屏动画提示词，120字以内，参考视频1和图1。'+PROMPT,
            agent_model='qwen4-max',skill_override='短剧复刻（视频转提示词）',video=['1',0],
            thinking_level='medium',video_fps=0,publish_to_oss=False,image_model='gpt-image-2',
            max_agent_turns=20,output_dir='ComfyUI-LLM-Agent',**{'reference_images.image0':['2',0]}),
            '20':node('HappyWan Preview Reference To Video',prompt=['16',1],reference_task_type='reference',
            resolution='720P',ratio='9:16',model='happywan',duration=2,audio=True,return_last_frame=False,
            image_01=['2',0],video_01=['1',0]),'21':preview('Wan 3.0 API')},
    }


def check(ok, label):
    if not ok:
        raise ValueError(label)


def record(root, name, value):
    with (root/name).open('x',encoding='utf8') as f:
        json.dump(value,f,ensure_ascii=False,indent=2)
        f.flush()
        os.fsync(f.fileno())


def upload(page, path, kind, digest):
    raw = path.read_bytes()
    check(hashlib.sha256(raw).hexdigest()==digest.lower(),'Unexpected synthetic source')
    status, name = page.evaluate('''async ([data,kind,name])=>{
      const body=new FormData();
      body.append(kind,new Blob([Uint8Array.from(atob(data),c=>c.charCodeAt(0))],{type:kind==='video'?'video/mp4':'image/png'}),name);
      const resp=await fetch('/api/upload/'+kind,{method:'POST',body,redirect:'error',mode:'same-origin'});
      return [resp.status,resp.ok?(await resp.json()).name:null];
    }''',[base64.b64encode(raw).decode(),kind,path.name])
    check(status==200 and re.fullmatch('[0-9a-f]{32}'+re.escape(path.suffix),name),f'Upload {kind} HTTP {status}')
    print('uploaded',kind,len(raw),status,flush=True)
    return name


def choose(batch, names):
    if names is None:
        return batch
    check(isinstance(names,(list,tuple)) and names and all(isinstance(n,str) and n in batch for n in names)
          and len(names)==len(set(names)), 'Expected a nonempty list of distinct providers')
    return {n:batch[n] for n in names}


def submit(page, source, output, *, paid=False, names=None):
    check(paid is True and page.evaluate('location.origin+location.pathname')==ORIGIN+'/', 'Confirm paid staff page')
    requested=tuple(choose(graphs('', ''), names))
    output,source=Path(output),Path(source)
    output.mkdir(parents=True,exist_ok=True)
    check(not any(output.iterdir()),'Existing submission. Inspect receipts first.')
    image=upload(page,source/'first.png','image','4E5C90D05CA5AE008FE892D30F13437FF13E5A423782F8C4317653A1E1DFA8F7')
    video=upload(page,source/'source.mp4','video','146E796B9BA8054F619899D124971C172FDCFD2A6ED7D844B0EA5F9DF1DA5051')
    batch=choose(graphs(image,video),requested)
    kinds=list({n['class_type'] for g in batch.values() for n in g.values()})
    check(page.evaluate('''async names=>{const resp=await fetch('/api/object_info',{redirect:'error'});
      const info=await resp.json();return resp.ok&&names.every(k=>Object.hasOwn(info,k))}''',kinds),'Missing business nodes')
    record(output,'started.json',dict(at=time.time(),names=list(batch),image=image,video=video))
    results=page.evaluate('''async batch=>Promise.all(Object.entries(batch).map(async ([name,prompt])=>{
       try {
         const resp=await fetch('/api/prompt',{method:'POST',headers:{'Content-Type':'application/json'},
            body:JSON.stringify({prompt}),redirect:'error',mode:'same-origin'});
         const data=await resp.json();
         return [name,resp.status,data.prompt_id||null,!!Object.keys(data.node_errors||{}).length];
       } catch {return [name,null,null,null]}
    }))''',batch)
    record(output,'response.json',results)
    print(results,flush=True)
    check(tuple(r[0] for r in results)==requested and len({r[2] for r in results})==len(requested)
          and all(status==200 and job and str(uuid.UUID(job,version=4))==job and not errors
          for _,status,job,errors in results),'Check acceptance before any further action')


def collect(page, output):
    """Resume using only the accepted IDs and same-origin, per-job output locations."""
    output = Path(output)
    results = output/'results'
    results.mkdir(exist_ok=True)
    check(page.evaluate('location.origin+location.pathname')==ORIGIN+'/', 'Expected employee page')
    status = {}
    for name, http, job, errors in json.loads((output/'response.json').read_text()):
        check(name in ('Seedance','Kling','Wan','HappyWan') and http==200 and not errors and
              str(uuid.UUID(job,version=4))==job,'Invalid submission receipt')
        dest = results/(name+'.mp4')
        if dest.exists():
            verified=json.loads((output/(name+'.json')).read_text())
            check(verified['job']==job and hashlib.sha256(dest.read_bytes()).hexdigest()==verified['sha256'],'Saved file changed')
            status[name]='saved'
            continue
        data = page.evaluate('''async job=>{
          const opts={redirect:'error',mode:'same-origin',cache:'no-store'};
          const r=await fetch('/api/history/'+job,opts);
          if(!r.ok)return {state:'history HTTP '+r.status};
          const h=(await r.json())[job];
          if(!h)return {state:'pending'};
          const status=h.status;
          if(status.status_str!=='success')return {state:'failed',nodes:status.messages.filter(m=>m[0]==='execution_error').map(m=>m[1].node_id)};
          const path=h.outputs?.['21']?.video_url?.[0];
          if(!path?.startsWith('/api/view?'))return {state:'missing preview'};
          const u=new URL(path,location.origin);
          if(u.origin!==location.origin||u.searchParams.get('type')!=='output'||
             !u.searchParams.get('subfolder')?.startsWith(job.replaceAll('-','')+'/'))return {state:'preview path mismatch'};
          const res=await fetch(path,opts);
          if(!res.ok||res.headers.get('content-type')!=='video/mp4')return {state:'preview HTTP '+res.status};
          const bytes=Number(res.headers.get('content-length'));
          if(!bytes||bytes>268435456)return {state:'unexpected size'};
          const blob=await res.blob();
          const base64=await new Promise((ok,no)=>{const f=new FileReader();f.onload=()=>ok(f.result.split(',')[1]);f.onerror=no;f.readAsDataURL(blob)});
          const links=h.prompt?.[2];
          return {state:'downloaded',bytes,base64,qwen:links?.['16']?.class_type==='ComfyUI-LLM Qwen Agent'&&
            JSON.stringify(links?.['20']?.inputs?.prompt)==='["16",1]',
            events:status.messages.filter(m=>['execution_start','execution_success'].includes(m[0])).map(m=>[m[0],m[1].timestamp])};
        }''',job)
        if data['state']!='downloaded':
            status[name]=data
            continue
        raw=base64.b64decode(data.pop('base64'),validate=True)
        check(len(raw)==data['bytes'] and raw[4:8]==b'ftyp','Invalid video response')
        data.update(job=job,sha256=hashlib.sha256(raw).hexdigest())
        with dest.open('xb') as f:
            f.write(raw)
        record(output,name+'.json',data)
        status[name]=data
    return status
