import {maskedUpload} from './prepare.mjs?v=6';
import factory from './mediainfo.mjs';

import {fills} from './face-track.mjs?v=2';

const adapter='AMBrowserFaceResult';
const cache=new Map();
const maxBytes=50*1024**2;

function eligible(graph, inputs) {
    const {scope,pad,min_confidence,max_gap,cross_check,on_failure,fill='blur',face_image_label=''}=inputs;
    if (scope!=='all' || !fills.includes(fill) || !Number.isFinite(pad) || pad<0 || pad>1 ||
        !Number.isFinite(min_confidence) || min_confidence<.1 || min_confidence>.95 ||
        !Number.isInteger(max_gap) || max_gap<0 || max_gap>30 || typeof cross_check!=='boolean' ||
        typeof face_image_label!=='string' || !['error','passthrough'].includes(on_failure)) return;
    const node=link=>Array.isArray(link) && link[1]===0 && graph[link[0]];
    let original=inputs.video, source=node(original), captions=[], remove=null;
    if (source?.class_type==='Video Preprocess Process Captions') {
        const params=source.inputs;
        // Preserve dynamic detection, paid erasure, shared branches and reports.
        if (!['none','blur'].includes(params.method) || typeof params.caption_boxes!=='string' ||
            Object.values(params).some(v=>Array.isArray(v) && v!==params.video) ||
            (params.ims_times && params.ims_times.trim())) return;
        const id=String(original[0]);
        const links=Object.values(graph).flatMap(n=>Object.values(n?.inputs||{}))
            .filter(v=>Array.isArray(v) && String(v[0])===id);
        if (links.length!==1) return;
        if (params.method==='blur' && params.caption_boxes.trim()) {
            if (params.caption_boxes.length>2048) return;
            captions=JSON.parse(params.caption_boxes);
            if (!Array.isArray(captions) || captions.length>8 || !captions.every(b=>
                Array.isArray(b) && b.length===4 && b.every(Number.isSafeInteger))) return;
        }
        remove=id;
        original=params.video;
        source=node(original);
    }
    if (source?.class_type==='Video Preprocess Validate') source=node(source.inputs.video);
    if (source?.class_type!=='LoadVideo' || typeof source.inputs.file!=='string') return;
    const path=source.inputs.file.replace(/ \[input\]$/,'').replaceAll('\\','/');
    return {path,original,captions,remove};
}

function processClip(job,signal) {
    return new Promise(resolve=>{
        signal?.throwIfAborted();
        const worker=new Worker(new URL('./face-worker.mjs?v=5',import.meta.url),{type:'module'});
        const finish=data=>{
            clearTimeout(timeout);
            signal?.removeEventListener('abort',abort);
            worker.terminate();
            resolve(data);
        };
        const abort=()=>finish(null);
        const timeout=setTimeout(abort,90000);
        signal?.addEventListener('abort',abort,{once:true});
        worker.onmessage=event=>finish(event.data);
        worker.onerror=worker.onmessageerror=abort;
        try { worker.postMessage(job); } catch { abort(); }
    });
}

async function validate(bytes,job,audio) {
    const info=await factory({format:'object',locateFile:()=>new URL('./MediaInfoModule.wasm',import.meta.url).href});
    try {
        const {media}=await info.analyzeData(bytes.length,(n,i)=>bytes.subarray(i,i+n));
        const video=media.track.find(t=>t['@type']==='Video');
        return video?.Width===job.width && video.Height===job.height && Number(video.FrameCount)===job.frames &&
            Math.abs(video.FrameRate-job.fps)<.002 && Math.abs(video.Duration-job.frames/job.fps)<1/job.fps &&
            media.track.filter(t=>t['@type']==='Audio').length===audio;
    } finally {info.close();}
}

async function convert(api,path,entry,settings,view,signal) {
    const {track,audio,size,seconds}=entry.media;
    const {Width:width,Height:height,FrameRate:fps,FrameRate_Mode:mode,Rotation:rotation}=track;
    const frames=Number(track.FrameCount);
    if (mode!=='CFR' || Number(rotation||0)!==0 || !Number.isSafeInteger(frames) || frames<2 || frames>360 ||
        !(seconds>0) || Math.abs(seconds-frames/fps)>.1 || size>maxBytes || width*height*1.5*frames>384*1024**2) return;
    const key=JSON.stringify([path,entry.tag,settings]);
    const hit=cache.get(key);
    if (hit) {
        const probe=await api.fetchApi(view(hit.name),{headers:{Range:'bytes=0-0'},cache:'no-store',signal});
        await probe.body?.cancel();
        if (probe.ok && probe.headers.get('ETag')===hit.tag) return hit;
        cache.delete(key);
    }
    const source=await api.fetchApi(view(path),{cache:'no-store',signal,timeoutMs:90000});
    if (source.status!==200 || source.headers.get('ETag')!==entry.tag) {
        await source.body?.cancel();
        return;
    }
    const file=await source.blob();
    if (file.size!==size) return;
    const job={file,width,height,frames,fps,settings};
    const result=await processClip(job,signal);
    signal?.throwIfAborted();
    if (!result?.bytes?.length || result.bytes.length>maxBytes || !await validate(result.bytes,job,audio)) return;
    const id=Array.from(crypto.getRandomValues(new Uint32Array(4)),n=>n.toString(16).padStart(8,'0')).join('');
    const name=`am_mask_${id}.mp4`;
    const body=await maskedUpload(new File([result.bytes],name,{type:'video/mp4'}),signal);
    const upload=await api.fetchApi('/upload/image',{method:'POST',body,signal,timeoutMs:90000});
    if (!upload.ok) return;
    const saved=await upload.json();
    if (saved.name!==name || saved.subfolder || saved.type!=='input') return;
    const probe=await api.fetchApi(view(name),{headers:{Range:'bytes=0-0'},cache:'no-store',signal});
    await probe.body?.cancel();
    const tag=probe.headers.get('ETag');
    if (!probe.ok || !tag) return;
    const value={name,tag,frames,faces:result.faces,size_bytes:body.get('image').size};
    if (cache.size>=32) cache.delete(cache.keys().next().value);
    cache.set(key,value);
    return value;
}

export async function prepareFaces(api,graph,signal,view,lookup) {
    if (!globalThis.OffscreenCanvas || !globalThis.Worker || navigator.deviceMemory<4) return;
    let supported=false, supportedFills=[], next=1;
    for (const node of Object.values(graph)) {
        if (node?.class_type!=='Video Preprocess Mask Faces') continue;
        try {
            const inputs=node.inputs;
            const plan=eligible(graph,inputs);
            if (!plan) continue;
            const {path,original,captions,remove}=plan;
            const entry=path && lookup(path);
            if (!entry?.media || entry.path!==path) continue;
            if (!supported) {
                const info=await api.fetchApi('/object_info/'+adapter,{signal,cache:'no-store'});
                if (!info.ok) return;
                const schema=(await info.json())[adapter];
                if (!schema) return;
                supportedFills=schema.input?.optional?.fill?.[0] || [];
                supported=true;
            }
            const {pad,min_confidence,cross_check,fill='blur'}=inputs;
            if (fill!=='blur' && !supportedFills.includes(fill)) continue;
            const result=await convert(api,path,entry,{pad,min_confidence,cross_check,fill,captions},view,signal);
            if (!result) continue;
            const {name,frames,faces,size_bytes}=result;
            while (Object.hasOwn(graph,String(next))) next++;
            const id=String(next++);
            graph[id]={class_type:'LoadVideo',inputs:{file:name}};
            node.class_type=adapter;
            if (remove!==null) delete graph[remove];
            node.inputs={source:original,masked:[id,0],label:inputs.face_image_label||'',
                frames,faces,size_bytes,pad,cross_check,...(fill==='blur' ? {} : {fill})};
        } catch {signal?.throwIfAborted();} // Keep the original node and its on_failure policy.
    }
}
