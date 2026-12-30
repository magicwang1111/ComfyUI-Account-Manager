"""MediaInput exercise with two named synthetic files, without changing the current graph."""

import base64
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from PIL import Image

ORIGIN='https://172.16.4.114'

PICK = r'''async ([image,video]) => {
  const until = async (predicate, reason) => {
    const end = performance.now()+15000;
    while(!predicate()) {
      if (performance.now()>end) throw new Error(reason);
      await new Promise(resolve=>setTimeout(resolve,60));
    }
  };
  const node=LiteGraph.createNode('MediaInput.Files');
  if (!node) throw new Error('Missing MediaInput.Files');
  const field=node.widgets.find(w=>w.name==='manifest');
  const host=node.widgets.find(w=>w.name==='media_panel')?.element;
  const root=host?.shadowRoot;
  if (!root) throw new Error('MediaInput panel not mounted');
  document.body.append(host);
  const meta={};
  try {
    const history=root.querySelector('button[title="选择当前账号的历史素材"]');
    if(!history) throw new Error('Missing input history');
    history.click();
    const modal=root.querySelector('dialog');
    const search=modal.querySelector('input[type=search]');
    await until(()=>!search.disabled,'Input list unavailable');
    for (const [file,type] of [[image,'img'],[video,'video']]) {
      search.value=file;
      search.dispatchEvent(new Event('input'));
      const choice=modal.querySelector('article');
      if(choice?.querySelector('label')?.title!==file) throw new Error('Expected file missing in input list');
      const preview=choice.querySelector(type);
      if(!preview) throw new Error('Preview missing');
      if (type==='img') {
        preview.loading='eager';
        await preview.decode();
        meta.image=[preview.naturalWidth,preview.naturalHeight];
      } else {
        preview.muted=true;
        await preview.play();
        await until(()=>preview.currentTime>0.08 && preview.videoWidth,'Preview not playing');
        preview.pause();
        meta.video=[preview.videoWidth,preview.videoHeight,preview.duration];
      }
      choice.querySelector('input[type=checkbox]').click();
    }
    modal.querySelector('button.add').click();
    const items=JSON.parse(field.value).items;
    if (items.length!==2 || items[0].file!==image || items[1].file!==video) throw new Error('Selection mismatch');
    meta.selected=items.map(item=>item.kind);
    return meta;
  } finally {
    root.querySelector('dialog')?.close();
    host.remove();
    node.onRemoved?.();
  }
}'''


def preview_graph(image, video):
    return {'1':{'class_type':'LoadImage','inputs':dict(image=image)},
            '2':{'class_type':'PreviewImage','inputs':dict(images=['1',0])},
            '3':{'class_type':'VHS_LoadVideo','inputs':dict(video=video,force_rate=0,custom_width=0,
                custom_height=0,frame_load_cap=1,skip_first_frames=0,select_every_nth=1)},
            '4':{'class_type':'PreviewImage','inputs':dict(images=['3',0])}}



def fixtures(folder):
    folder=Path(folder)
    folder.mkdir(parents=True,exist_ok=True)
    png,mp4=folder/'probe.png',folder/'probe.mp4'
    if png.exists() or mp4.exists():
        raise FileExistsError('Use a new folder for synthetic sources')
    Image.new('RGBA',(2048,1024),(60,137,219,119)).save(png)
    subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=s=1280x720:r=30',
        '-f','lavfi','-i','sine=frequency=590:sample_rate=48000','-t','1','-c:v','libx264',
        '-threads','2','-preset','ultrafast','-c:a','aac',str(mp4)],check=True)
    return png,mp4


def save(folder,name,data):
    with (folder/name).open('x',encoding='utf8') as f:
        json.dump(data,f,indent=2)


def require(test,reason):
    if not test:
        raise ValueError(reason)


def ready(page):
    require(page.evaluate('location.origin+location.pathname')==ORIGIN+'/','Open the authenticated staff editor')
    page.wait_for_function('''()=>window.LiteGraph?.registered_node_types?.['MediaInput.Files'] &&
        window.app?.extensions?.some(t=>t.name==='AccountManager.UploadExperience')''',timeout=30000)
    info=page.evaluate('''async ()=>{
      await WebAssembly.compile(new Uint8Array([0,97,115,109,1,0,0,0]));
      const r=await fetch('/am/uploads/limits',{cache:'no-store',redirect:'error'});
      return {wasm:true,isolated:crossOriginIsolated,limits:await r.json()};
    }''')
    require(info['limits']['image']>0 and info['limits']['video']>0,'Invalid upload limits')
    return info


def upload_samples(page,folder):
    """Use a dedicated staff tab. Observe only the synthetic multipart requests."""
    folder=Path(folder)
    info=ready(page)
    png,mp4=fixtures(folder)
    save(folder,'browser.json',info)
    names=[]
    for path,kind in [(png,'image'),(mp4,'video')]:
        endpoint='/api/upload/'+kind
        with page.expect_request(lambda r:r.method=='POST' and r.url==ORIGIN+endpoint,timeout=90000) as sent:
            status,name=page.evaluate('''async ([data,kind,filename])=>{
              const body=new FormData();
              const file=new File([Uint8Array.from(atob(data),c=>c.charCodeAt(0))],filename,
                                  {type:kind==='video'?'video/mp4':'image/png'});
              body.append(kind,file);
              const r=await window.comfyAPI.api.api.fetchApi('/upload/'+kind,{method:'POST',body,redirect:'error'});
              return [r.status,r.ok?(await r.json()).name:null];
            }''',[base64.b64encode(path.read_bytes()).decode(),kind,path.name])
        require(status==200 and isinstance(name,str) and re.fullmatch('[0-9a-f]{32}'+re.escape(path.suffix),name),
                f'Upload {kind} HTTP {status}')
        save(folder,kind+'.json',dict(name=name,http=status,source=path.stat().st_size))
        names.append(name)
        payload=sent.value.post_data_buffer or b''
        head,_,data=payload.partition(b'\r\n\r\n')
        boundary=head.split(b'\r\n',1)[0]
        require(boundary.startswith(b'--') and ('filename="'+path.name+'"').encode() in head,
                'Missing synthetic multipart body')
        raw,sep,tail=data.partition(b'\r\n'+boundary+b'--')
        require(sep and not tail.strip() and 0<len(raw)<=info['limits'][kind],'Malformed media upload')
        with (folder/('sent'+path.suffix)).open('xb') as f:
            f.write(raw)
    return names


def verify_samples(page,folder):
    """Exercise the real input library with a fresh tab and no graph edits."""
    folder=Path(folder)
    ready(page)
    pair=[json.loads((folder/(kind+'.json')).read_text())['name'] for kind in ('image','video')]
    def restrict(route):
        query=parse_qs(urlsplit(route.request.url).query)
        if query.get('filename',[''])[0] in pair and query.get('type')==['input']:
            route.continue_()
        else:
            route.abort()
    view=re.compile(r'^'+re.escape(ORIGIN)+r'/(?:api/)?view\?')
    page.route(view,restrict)
    try:
        result=page.evaluate(PICK,pair)
        require(result['image']==[2048,1024] and result['video'][:2]==[1024,576] and
                result['selected']==['image','video'],'Input dimensions or selection')
        result['files']=[]
        for name in pair:
            data=page.evaluate('''async name=>{
              const u='/api/view?'+new URLSearchParams({filename:name,type:'input'});
              const opts={cache:'no-store',redirect:'error'};
              const a=await fetch(u,opts), b=await fetch(u,{...opts,headers:{Range:'bytes=0-63'}});
              if(a.status!==200||b.status!==206||!a.headers.get('ETag')||
                  a.headers.get('ETag')!==b.headers.get('ETag'))throw Error('Mixed revisions');
              const raw=new Uint8Array(await a.arrayBuffer()),part=new Uint8Array(await b.arrayBuffer());
              if(b.headers.get('Content-Range')!==`bytes 0-63/${raw.length}`||part.length!==64||
                 !part.every((v,i)=>v===raw[i]))throw Error('Range mismatch');
              const base64=await new Promise((ok,no)=>{const f=new FileReader();f.onerror=no;
                f.onload=()=>ok(f.result.split(',')[1]);f.readAsDataURL(new Blob([raw]))});
              return {full:a.status,part:b.status,sameVersion:true,size:raw.length,base64};
            }''',name)
            raw=base64.b64decode(data.pop('base64'),validate=True)
            require(len(raw)==data['size'],'Wrong download size')
            with (folder/('stored'+Path(name).suffix)).open('wb') as f:
                f.write(raw)
            result['files'].append(data)
        for prefix in ('sent','stored'):
            with Image.open(folder/(prefix+'.png')) as im:
                require(im.size==(2048,1024) and im.getpixel((30,30))[3]==119,'Alpha or dimensions changed')
            streams=json.loads(subprocess.check_output(['ffprobe','-v','error','-show_entries',
                'stream=codec_name,width,height,avg_frame_rate,nb_frames','-of','json',str(folder/(prefix+'.mp4'))]))['streams']
            v,a=streams
            require((v['codec_name'],v['width'],v['height'],v['avg_frame_rate'],a['codec_name'])==
                    ('h264',1024,576,'24/1','aac'),'Wrong video encoding')
            result[prefix]=streams
        save(folder,'library.json',result)
        return result
    finally:
        page.unroute(view,restrict)


def preview(page,folder):
    """Queue exactly one local-only image / video preview using the verified pair."""
    folder=Path(folder)
    ready(page)
    require((folder/'library.json').is_file(),'Check the input library first')
    pair=[json.loads((folder/(kind+'.json')).read_text())['name'] for kind in ('image','video')]
    graph=preview_graph(*pair)
    require({node['class_type'] for node in graph.values()}=={'LoadImage','PreviewImage','VHS_LoadVideo'},'Local only')
    save(folder,'started.json',dict(at=time.time(),pair=pair))
    row=page.evaluate('''async prompt=>{
      const r=await fetch('/api/prompt',{method:'POST',redirect:'error',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({prompt})});
      const data=await r.json();
      return ['local',r.status,data.prompt_id||null,!!Object.keys(data.node_errors||{}).length];
    }''',graph)
    save(folder,'response.json',[row])
    require(row[1]==200 and row[2] and str(uuid.UUID(row[2],version=4))==row[2] and not row[3],'Check local receipt')
    return row
