import {maskedUpload as preparedUpload} from './prepare.mjs?v=5';

const mute='Video Preprocess Remove Audio';
const types=new Set(['Video Slice','VideoTrim','VideoCrop',mute,'GetVideoComponents','TrimAudioDuration']);
const results=new Map();
const maxSource=128*1024**2;

function edges(graph) {
    const map=new Map();
    for (const [id,node] of Object.entries(graph)) for (const [key,link] of Object.entries(node?.inputs||{})) {
        if (!Array.isArray(link) || link.length!==2 || !Number.isInteger(link[1])) continue;
        const src=String(link[0]);
        if (!map.has(src)) map.set(src,[]);
        map.get(src).push({id,key,slot:link[1]});
    }
    return map;
}

function plan(graph,uses,id) {
    const {class_type:type,inputs:i}=graph[id];
    const consumers=uses.get(id)||[];
    const preview=type==='VideoTrim'||type==='VideoCrop';
    if (!i || (!preview && !consumers.length)) return;
    const components=type==='GetVideoComponents';
    if (consumers.some(c=>c.slot!==(components?1:0))) return;
    const edit={},drop=[];
    let link=i.video;
    if (type==='TrimAudioDuration') {
        if (!Number.isFinite(i.start_index) || !Number.isFinite(i.duration) || i.duration<=0) return;
        edit.audio=true;
        edit.trim={start_index:i.start_index,duration:i.duration};
        link=i.audio;
        if (Array.isArray(link) && link[1]===1 && graph[link[0]]?.class_type==='GetVideoComponents') {
            if (uses.get(String(link[0]))?.length!==1) return;
            drop.push(String(link[0]));
            link=graph[link[0]].inputs.video;
        }
    } else if (components) edit.audio=true;
    else if (type===mute) edit.silent=true;
    else if (type==='VideoCrop') {
        const rect=i.crop?.crop;
        if (!rect || ![rect.x,rect.y,rect.width,rect.height].every(Number.isSafeInteger) || rect.width<=0 || rect.height<=0) return;
        edit.crop={x:rect.x,y:rect.y,width:rect.width,height:rect.height};
    }
    let trim=type==='VideoTrim' ? i.trim?.trim : type==='Video Slice' ? i : null;
    let strict=i.strict_duration;
    // A plain slice has no visible preview, so fuse it into a single downstream edit.
    if ((type===mute || type==='VideoCrop') && Array.isArray(link) && link[1]===0 &&
            graph[link[0]]?.class_type==='Video Slice' && uses.get(String(link[0]))?.length===1) {
        drop.push(String(link[0]));
        trim=graph[link[0]].inputs;
        strict=trim.strict_duration;
        link=trim.video;
    }
    if (type==='VideoTrim' || type==='Video Slice' || trim) {
        if (!trim || !Number.isFinite(trim.start_time) || !Number.isFinite(trim.duration) || trim.duration<0 ||
            typeof strict!=='boolean' || (!trim.start_time && !trim.duration)) return;
        edit.trim={start_time:trim.start_time,duration:trim.duration,strict_duration:strict};
    }
    if (!Array.isArray(link) || link[1]!==0) return;
    const source=String(link[0]), loader=graph[source];
    const audioLoader=type==='TrimAudioDuration' && !drop.length;
    if (loader?.class_type!==(audioLoader?'LoadAudio':'LoadVideo')) return;
    const raw=loader.inputs?.[audioLoader?'audio':'file'];
    if (typeof raw!=='string') return;
    const path=raw.replace(/ \[input\]$/,'').replaceAll('\\','/');
    if (!path || path.startsWith('/') || path.includes(':') || path.split('/').includes('..') ||
        !/\.(mp4|m4v|webm|mov|mkv|wav|flac|ogg|m4a|aac|mp3|opus)$/i.test(path)) return;
    return {id,type,source,path,edit,preview,drop,components,consumers};
}

function execute(file,edit,signal) {
    return new Promise(resolve=>{
        signal?.throwIfAborted();
        const worker=new Worker(new URL('./edit-worker.mjs?v=1',import.meta.url),{type:'module'});
        function finish(bytes) {
            clearTimeout(timer);
            signal?.removeEventListener('abort',cancel);
            worker.terminate();
            resolve(bytes);
        }
        const cancel=()=>finish(null);
        const timer=setTimeout(cancel,120000);
        signal?.addEventListener('abort',cancel,{once:true});
        worker.onerror=worker.onmessageerror=cancel;
        worker.onmessage=e=>finish(e.data.bytes);
        try {worker.postMessage({file,edit});} catch {cancel();}
    });
}

async function render(api,view,{path,edit},signal) {
    async function inspect(name) {
        const response=await api.fetchApi(view(name),{signal,cache:'no-store',headers:{Range:'bytes=0-0'}});
        await response.body?.cancel();
        if (!response.ok) return {};
        return {tag:response.headers.get('ETag'),size:Number(response.status===206 ?
            response.headers.get('Content-Range')?.split('/')[1] : response.headers.get('Content-Length'))};
    }
    const {tag,size}=await inspect(path);
    if (!tag || !(size>0 && size<=maxSource)) return;
    const key=JSON.stringify([path,tag,edit]);
    const cached=results.get(key);
    if (cached) {
        if ((await inspect(cached.name)).tag===cached.tag) return cached.name;
        results.delete(key);
    }
    const response=await api.fetchApi(view(path),{signal,cache:'no-store',timeoutMs:120000});
    if (response.status!==200 || response.headers.get('ETag')!==tag) {
        await response.body?.cancel();
        return;
    }
    const file=await response.blob();
    if (file.size!==size) return;
    const bytes=await execute(file,edit,signal);
    signal?.throwIfAborted();
    if (!bytes?.length || (await inspect(path)).tag!==tag) return;
    const suffix=edit.audio?'wav':'mp4';
    const uuid=Array.from(crypto.getRandomValues(new Uint32Array(4)),n=>n.toString(16).padStart(8,'0')).join('');
    const name=`am_edit_${uuid}.${suffix}`;
    const body=await preparedUpload(new File([bytes],name,{type:edit.audio?'audio/wav':'video/mp4'}),signal);
    const upload=await api.fetchApi('/upload/image',{method:'POST',body,signal,timeoutMs:120000});
    if (!upload.ok) return;
    const saved=await upload.json();
    if (saved.name!==name || saved.subfolder || saved.type!=='input') return;
    const output=await inspect(name);
    if (!output.tag || output.size!==body.get('image').size) return;
    if (results.size>=64) results.delete(results.keys().next().value);
    results.set(key,{name,tag:output.tag});
    return name;
}

export async function prepareEdits(api,graph,signal,view) {
    if (!globalThis.Worker) return false;
    const uses=edges(graph), plans=[];
    for (const [id,node] of Object.entries(graph)) {
        if (!types.has(node?.class_type)) continue;
        const candidate=plan(graph,uses,id);
        if (candidate) plans.push(candidate);
    }
    const fused=new Set(plans.flatMap(p=>p.drop));
    let changed=false, next=1;
    for (const p of plans) {
        if (fused.has(p.id)) continue;
        let name;
        try { name=await render(api,view,p,signal); }
        catch { signal?.throwIfAborted(); continue; }
        if (!name) continue;
        const node=graph[p.id];
        if (p.preview) {
            while (Object.hasOwn(graph,String(next))) next++;
            const clone=String(next++);
            graph[clone]={class_type:'LoadVideo',inputs:{file:name}};
            // Keep output nodes and their existing UI preview IDs. The edit is baked in.
            node.inputs=p.type==='VideoCrop' ? {video:[clone,0],crop:{crop:{x:0,y:0,width:0,height:0}}} :
                {video:[clone,0],trim:{trim:{start_time:0,duration:0}},strict_duration:false};
        } else {
            node.class_type=p.edit.audio?'LoadAudio':'LoadVideo';
            node.inputs=p.edit.audio?{audio:name}:{file:name};
            if (p.components) for (const c of p.consumers) graph[c.id].inputs[c.key]=[p.id,0];
        }
        for (const id of p.drop) delete graph[id];
        if (!edges(graph).has(p.source)) delete graph[p.source];
        changed=true;
    }
    return changed;
}
