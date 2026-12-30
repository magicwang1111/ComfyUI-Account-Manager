import { videoRules } from './video-rules.mjs?v=2';
import { imageDimensions } from './image.mjs?v=3';
import { app } from '/scripts/app.js';
import { encodedSeconds, mediaLimits, prepareMedia } from './prepare.mjs?v=7';

const videoFields = new Map([['LoadVideo', 'file'], ['VHS_LoadVideo', 'video'], ['VHS_LoadVideoFFmpeg', 'video']]);
const references = new Set(['ComfyUI-Seedance Multimodal-to-Video', 'ComfyUI-Seedance 2.5 Omni-to-Video',
    'HappyWan Preview Reference To Video', 'HappyWan Preview Frame To Video',
    'Wan 3.0 API Reference To Video', 'Wan 3.0 API Frame To Video']);
// Leave space for Base64 expansion, prompts and the JSON envelope in an inline Gemini call.
const inlineNodes = new Set(['Gemini','GPT','Claude','Qwen','Qwen Bailian'].map(name=>'ComfyUI-LLM '+name));
const batchNodes = new Set(['BatchImagesNode','ImageBatch']);
const MiB = 1024**2;
const normalize = path => path.replace(/ \[input\]$/, '').replaceAll('\\','/');
const checked = new Map();
let pending = Promise.resolve();

function view(path) {
    const parts = path.split('/');
    return '/view?' + new URLSearchParams({filename: parts.pop(), type:'input', subfolder:parts.join('/')});
}

// Count each batch occurrence, including repeats, but only encode a shared file once.
async function inlineBudgets(graph, signal) {
    const caps = new Map();
    let limits;
    function cap(path, bytes) {
        const key = normalize(path);
        caps.set(key, Math.min(caps.get(key) ?? Infinity, Math.floor(bytes)));
    }
    function collect(link, images, visiting = new Set()) {
        if (!Array.isArray(link) || link[1] !== 0) return;
        const id = String(link[0]), source = graph[id];
        if (!source?.inputs || visiting.has(id)) return;
        if (source.class_type === 'LoadImage' && typeof source.inputs.image === 'string') {
            images.push(source.inputs.image);
        } else if (batchNodes.has(source.class_type)) {
            visiting.add(id);
            for (const [k,v] of Object.entries(source.inputs)) if (/image/i.test(k)) collect(v, images, visiting);
            visiting.delete(id);
        }
    }
    for (const node of Object.values(graph)) {
        if (!inlineNodes.has(node?.class_type) || !node.inputs) continue;
        const inputs = node.inputs, images = [];
        collect(inputs.image, images);
        const source = Array.isArray(inputs.video) && graph[inputs.video[0]];
        const video = node.class_type === 'ComfyUI-LLM Gemini' && source?.class_type === 'LoadVideo' &&
            typeof source.inputs?.file === 'string' ? source.inputs.file : null;
        if (!images.length && !video) continue;
        limits ??= await mediaLimits(signal);
        const text = new TextEncoder().encode(JSON.stringify([inputs.system_prompt, inputs.user_prompt])).length;
        // Aim below the 16 MiB transport budget to allow for MP4 remux and JPEG re-encoding.
        const available = Math.floor((15 * MiB - text) / 4) * 3 - 2 * (images.length + 1);
        if (available <= 0) throw new Error('提示词过长，无法为素材预留空间');
        const imagePool = video ? Math.min(available / 2, images.length * 1.5 * MiB) : available;
        const videoBytes = video ? Math.min(limits.video, 10 * MiB, available - imagePool) : 0;
        if (video) cap(video, videoBytes);
        for (const path of images) cap(path, Math.min(limits.image, (available - videoBytes) / images.length));
    }
    return caps;
}

// Read file headers from the authenticated input view. No server-side decoding.

async function inspect(api, path, video, signal, inline, range, limits, snapshot = null) {
    const url = view(path);
    const read = (start, count) => api.fetchApi(url, {signal, cache:'no-store',
        headers:{Range:`bytes=${start}-${start + count - 1}`}});
    const key = `${video}:${inline}:${limits?.targetPixels ? `px${limits.targetPixels}:` : ""}${range ? `${range.min}-${range.max}:` : ""}${path}`;
    const cached = !snapshot && checked.get(key);
    // Never splice bytes across revisions. Re-analyze one complete response at most once.
    async function restart(response) {
        checked.delete(key);
        if (response.status !== 200) {
            await response.body?.cancel();
            if (![206, 304, 412, 416].includes(response.status)) throw new Error('Input unavailable');
            response = await api.fetchApi(url, {signal, cache:'no-store', timeoutMs:300000});
        }
        if (snapshot || response.status !== 200) throw new Error('Input unavailable');
        return inspect(api, path, video, signal, inline, range, limits, response);
    }
    const first = snapshot || await read(0, cached ? 1 : 65536);
    if (!snapshot && [304, 412, 416].includes(first.status)) return restart(first);
    if (!first.ok) throw new Error('Input unavailable');
    const tag = first.headers.get('ETag');
    if (cached && (!tag || tag !== cached.tag)) {
        await first.body?.cancel();
        checked.delete(key);
        return inspect(api, path, video, signal, inline, range, limits);
    }
    if (tag && cached?.tag === tag) {
        await first.body?.cancel();
        if (cached.path === path) return cached;
        const probe = await api.fetchApi(view(cached.path), {signal, cache:'no-store', headers:{Range:'bytes=0-0'}});
        await probe.body?.cancel();
        if (probe.ok && cached.resultTag && probe.headers.get('ETag') === cached.resultTag) return cached;
        checked.delete(key);
        return inspect(api, path, video, signal, inline, range, limits);
    }
    const head = new Uint8Array(await first.arrayBuffer());
    const size = first.status === 200 ? head.length : Number(first.headers.get('Content-Range')?.split('/')[1]);
    if (!Number.isSafeInteger(size) || size <= 0) throw new Error('Invalid input length');
    const {default:factory} = await import('./mediainfo.mjs');
    const info = await factory({format:'object', chunkSize:65536,
        locateFile:()=>new URL('./MediaInfoModule.wasm', import.meta.url).href});
    let track, seconds, fallback, audio;
    try {
        const result = await info.analyzeData(size, async (count, offset) => {
            if (offset >= size || count <= 0) return new Uint8Array();
            count = Math.min(count, size - offset);
            if (offset + count <= head.length) return head.subarray(offset, offset + count);
            const part = await read(offset, count);
            if (part.status !== 206 || part.headers.get('ETag') !== tag ||
                part.headers.get('Content-Range') !== `bytes ${offset}-${offset + count - 1}/${size}`) {
                fallback = part;
                throw new Error('Retry media snapshot');
            }
            return new Uint8Array(await part.arrayBuffer());
        });
        track = result.media?.track.find(t => t['@type'] === (video ? 'Video' : 'Image'));
        audio = result.media?.track.filter(t => t['@type'] === 'Audio').length;
        seconds = Number(result.media?.track.find(t => t['@type'] === 'General')?.Duration || track?.Duration);
    } catch (error) {
        if (!fallback) throw error;
    } finally { info.close(); }
    if (fallback) return restart(fallback);
    const {Width:w, Height:h, FrameRate:fps, FrameRate_Maximum:maxFps, FrameRate_Mode:mode} = track || {};
    if (range && !(seconds >= range.min)) {
        throw new Error(`${path} 无法读取时长或不足 ${range.min} 秒，请更换参考视频`);
    }
    const trim = range && seconds > range.max - 0.1;
    const sizeTarget = !video && limits?.targetPixels && w > 0 && h > 0 && imageDimensions(+w,+h,limits);
    const fits = video ? Math.max(w,h) <= 1024 && fps > 0 && (mode !== 'VFR' || maxFps > 0) && Math.max(fps,maxFps || 0) <= 24 :
        sizeTarget ? +w === sizeTarget[0] && +h === sizeTarget[1] : Math.min(w,h) >= 256 && Math.max(w,h) <= 5760;
    const valid = !trim && (!inline || size <= inline) && w > 0 && h > 0 && fits;
    let result = path, resultTag, outputSeconds = seconds;
    if (!valid) {
        let blob;
        if (head.length === size) blob = new Blob([head]);
        else {
            const full = await api.fetchApi(url, {signal, cache:'no-store',timeoutMs:300000});
            if (full.status !== 200 || full.headers.get('ETag') !== tag) return restart(full);
            blob = await full.blob();
        }
        const body = new FormData();
        const file = new File([blob],path.split('/').pop(),{type:first.headers.get('Content-Type') || ''});
        body.append('image',file);
        const budget = inline || range || limits ? {bytes:inline || undefined, seconds, range, limits} : null;
        const ready = await prepareMedia(body, signal, budget);
        const converted = ready.get('image');
        if (range) outputSeconds = encodedSeconds(converted);
        if (inline && converted.size > inline) throw new Error('素材压缩后仍超过请求上限');
        if (converted !== file) {
            ready.set('image',converted, (trim ? `am_${range.max}s_` : 'am_') + converted.name.slice(-100));
            const upload = await api.fetchApi('/upload/image', {method:'POST',body:ready,signal,timeoutMs:300000});
            if (!upload.ok) throw new Error('Input upload failed');
            const saved = await upload.json();
            if (!saved.name || saved.subfolder || saved.type !== 'input') throw new Error('Invalid upload result');
            result = saved.name;
            const probe = await api.fetchApi(view(result), {signal, cache:'no-store', headers:{Range:'bytes=0-0'}});
            await probe.body?.cancel();
            if (!probe.ok) throw new Error('Input unavailable');
            resultTag = probe.headers.get('ETag');
        }
    }
    if (checked.size >= 256) checked.delete(checked.keys().next().value);
    const entry = {tag,path:result,resultTag, seconds:outputSeconds, trim, notice:range && seconds > range.max + 0.1,
        media: video && valid ? {track, audio, size, seconds} : null};
    if (tag) checked.set(key, entry);
    return entry;
}

// The server remains authoritative when extensions submit unknown node types.
function checkImages(graph, targets, outputTypes) {
    if (!outputTypes?.size && !Array.isArray(targets)) return;
    const stack = Array.isArray(targets) ? [...targets] : Object.keys(graph).filter(id => outputTypes.has(graph[id]?.class_type));
    const seen = new Set();
    while (stack.length) {
        const id = stack.pop();
        if (seen.has(id)) continue;
        seen.add(id);
        const node = graph[id];
        const image = node?.inputs?.image;
        if (node?.class_type === 'LoadImage' && (image == null ||
            (typeof image === 'string' && ['', '.'].includes(normalize(image).trim())))) {
            throw new Error(`${id} 号节点「加载图像」尚未选择图片，请上传或选择图片后再运行。`);
        }
        for (const value of Object.values(node?.inputs || {})) {
            if (Array.isArray(value) && value.length === 2 && typeof value[0] === 'string' &&
                Number.isInteger(value[1])) stack.push(value[0]);
        }
    }
    return seen;
}

// Only rewrite the execution copy. Preserve the saved graph and unrelated image branches.
export async function preparePrompt(api, options, outputTypes) {
    if (typeof options.body !== 'string') return options;
    const data = JSON.parse(options.body);
    const graph = data?.prompt;
    if (!graph) return options;
    const staff = new URL(import.meta.url).pathname.startsWith('/extensions/am114/ingest-');
    const active = options.body.includes('LoadImage') ? checkImages(graph, data.partial_execution_targets, outputTypes) : null;
    let edited=false;
    if (!data.partial_execution_targets && !data.partial_execution_list && Object.values(graph).some(n=>['Video Slice','VideoTrim','VideoCrop',
            'Video Preprocess Remove Audio','GetVideoComponents','TrimAudioDuration'].includes(n?.class_type))) {
        const task=pending.then(async()=>{
            const {prepareEdits}=await import('./edit-prompt.mjs?v=4');
            edited=await prepareEdits(api,graph,options.signal,view);
        });
        pending=task.catch(()=>{});
        await pending;
        options.signal?.throwIfAborted();
    }
    const files = new Map();
    const inlineFiles = await inlineBudgets(graph, options.signal);
    async function resolve(value, video, range, totals, limits) {
        if (typeof value !== 'string') return value;
        const path = normalize(value);
        if (!path || path.includes(':') || path.startsWith('/') || path.split('/').includes('..') ||
            !(video ? /\.(mp4|m4v|mov|webm|mkv|avi|mts|m2ts|flv|wmv|3gp|mpg|mpeg|ts)$/i : /\.(png|jpe?g|webp|bmp|avif|gif)$/i).test(path)) return value;
        const key = JSON.stringify([path, range?.min, range?.max, limits?.targetPixels]);
        if (!files.has(key)) {
            const task = pending.then(()=>inspect(api,path,video,options.signal,range ? false : inlineFiles.get(path) || false,range,limits));
            pending = task.catch(()=>{});
            files.set(key,task);
        }
        const result = await files.get(key);
        if (range) {
            if (!result.trim && !inlineFiles.has(path)) files.set(JSON.stringify([path,null,null,null]),files.get(key));
            totals.seconds += result.seconds;
            if (range.total != null && totals.seconds > range.total) throw new Error(`参考视频合计时长超过 ${range.total} 秒，请缩短素材后重试`);
            if (result.notice) notices.add(`${path} 已截取前 ${range.max - 0.1} 秒`);
        }
        return result.path === path ? value : result.path;
    }
    // Group by loader before changing any links. Other consumers keep their full clip.
    const notices = new Set(), uses = new Map();
    for (const node of Object.values(graph)) {
        const rules = videoRules.filter(rule => rule.node === node?.class_type &&
            Object.entries(rule.when || {}).every(([key,pattern]) =>
                typeof node.inputs?.[key] === 'string' && pattern.test(node.inputs[key])));
        const totals = {seconds:0};
        for (const [key, link] of Object.entries(node?.inputs || {})) {
            if (!Array.isArray(link) || graph[link[0]]?.class_type !== 'LoadVideo') continue;
            const id = String(link[0]);
            if (!uses.has(id)) uses.set(id, []);
            const range = link[1] === 0 ? rules.find(rule => rule.field.test(key)) : null;
            uses.get(id).push({node,key,range,totals});
        }
    }
    let modeChanged = false;
    const clones = new Map();
    let next = 1;
    const originalNodes = Object.entries(graph);
    for (const [id, consumers] of uses) {
        if (!consumers.some(c => c.range)) {
            uses.delete(id);
            continue;
        }
        const source = graph[id], original = source.inputs?.file;
        const variants = new Map();
        // Keep the longest variant on the original loader, cloning only different outputs.
        consumers.sort((a,b) => (b.range?.max ?? Infinity) - (a.range?.max ?? Infinity));
        for (const {node,key,range,totals} of consumers) {
            const file = await resolve(original,true,range,totals);
            if (!variants.has(file)) {
                let target = id;
                if (variants.size) {
                    while (Object.hasOwn(graph, String(next))) next++;
                    target = String(next++);
                    graph[target] = {...source, inputs:{...source.inputs, file}};
                } else if (source.inputs) source.inputs.file = file;
                variants.set(file,target);
            }
            if (variants.get(file) !== id) node.inputs[key] = [variants.get(file),0];
        }
    }
    let staffLimits;
    async function reference(link, limits, visiting = new Set()) {
        if (!Array.isArray(link) || link[1] !== 0) return link;
        const id = String(link[0]);
        const variant = JSON.stringify([id,limits?.targetPixels]);
        if (clones.has(variant)) return [clones.get(variant), 0];
        if (visiting.has(id)) return link;
        const source = graph[id];
        if (!source?.inputs) return link;
        let inputs;
        if (source.class_type === 'LoadImage') {
            const image = await resolve(source.inputs.image, false, undefined, undefined, limits);
            if (image === source.inputs.image) return link;
            inputs = {...source.inputs, image};
        } else if (batchNodes.has(source.class_type)) {
            visiting.add(id);
            for (const [key, child] of Object.entries(source.inputs)) {
                if (!/image/i.test(key)) continue;
                const updated = await reference(child, limits, visiting);
                if (updated === child) continue;
                inputs ??= {...source.inputs};
                inputs[key] = updated;
            }
            visiting.delete(id);
            if (!inputs) return link;
        } else return link;
        while (Object.hasOwn(graph, String(next))) next++;
        const clone = String(next++);
        graph[clone] = {...source, inputs};
        clones.set(variant, clone);
        return [clone, 0];
    }
    for (const [id,node] of originalNodes) {
        // The provider sometimes interprets auto as video editing even without a source video.
        if (node?.class_type === 'HappyWan Preview Reference To Video' && node.inputs?.reference_task_type === 'auto') {
            const keys = Object.keys(node.inputs);
            if (keys.some(k => /^image_\d+$/.test(k) && Array.isArray(node.inputs[k])) &&
                !keys.some(k => /video/i.test(k))) {
                node.inputs.reference_task_type = 'reference';
                modeChanged = true;
            }
        }
        const field = videoFields.get(node?.class_type);
        if (field && node.inputs && !uses.has(id)) node.inputs[field] = await resolve(node.inputs[field],true);
        if (!references.has(node?.class_type) && !inlineNodes.has(node?.class_type)) continue;
        if (staff && active && !active.has(id)) continue;
        const images = Object.entries(node.inputs || {}).filter(([key,link]) => /image/i.test(key) && Array.isArray(link));
        if (!images.length) continue;
        let limits;
        if (staff && references.has(node.class_type)) {
            staffLimits ??= await mediaLimits(options.signal);
            // Every connected slot is serialized separately, even when it reuses the same file.
            const pixels = Math.floor(staffLimits.referenceBytes / (12 * images.length));
            limits = pixels < staffLimits.targetPixels ? {...staffLimits, targetPixels:pixels} : staffLimits;
        }
        for (const [key,link] of images) node.inputs[key] = await reference(link, limits);
    }
    if (!data.partial_execution_targets && Object.values(graph).some(n=>n?.class_type==='Video Preprocess Mask Faces')) {
        const task=pending.then(async()=>{
            const {prepareFaces}=await import('./face-prompt.mjs?v=7');
            await prepareFaces(api,graph,options.signal,view,path=>checked.get(`true:${inlineFiles.get(path) || false}:${path}`));
        });
        pending=task.catch(()=>{});
        await pending;
        options.signal?.throwIfAborted();
    }
    for (const detail of notices) app.extensionManager?.toast?.add({severity:'warn',summary:'参考视频已自动裁剪',detail,life:7000});
    return edited || files.size || modeChanged ? {...options,body:JSON.stringify(data)} : options;
}
