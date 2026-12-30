import { registerRequestHook } from './requestHooks.mjs';
import { app } from '/scripts/app.js';
import { api } from '/scripts/api.js';

import { staff, needsMedia, prepareMedia } from '../video/prepare.mjs?v=8';
import { preparePrompt } from '../video/preflight.mjs?v=17';

const routes = new Set(['/upload/video','/upload/image','/upload/mask','/easyuse/upload/csv','/assets']);
const selectedAt = new WeakMap();
document.addEventListener('change',event=>{
    if (event.target instanceof HTMLInputElement && event.target.type==='file')
        for (const file of event.target.files||[]) selectedAt.set(file,performance.now());
},true);
function beforeRequest(body,started) {
    const files=body instanceof FormData?[...body.values()]:[body];
    const times=files.filter(f=>f instanceof Blob&&selectedAt.has(f)).map(f=>selectedAt.get(f));
    return times.length?started-Math.min(...times):null;
}
function ingress(url) {
    try { const u = new URL(url, location.href); return u.origin === location.origin && routes.has(u.pathname.replace(/^\/api(?=\/)/,'')); }
    catch { return false; }
}
function mediaRoute(url) {
    return ingress(url) && !new URL(url, location.href).pathname.endsWith('/upload/mask');
}
function fileBytes(body) {
    if (body instanceof Blob) return body.size;
    if (body instanceof FormData) return [...body.values()].reduce((n,v)=>n+(v instanceof Blob?v.size:0),0);
    return null;
}
function report(upload_id, data) {
    if (!upload_id) return;
    fetch('/am/uploads/client',{method:'POST',headers:{'Content-Type':'application/json','X-AM-Action':'1'},
        body:JSON.stringify({upload_id,page_id:window.__amDiagnosticPageId,...data}),keepalive:true}).catch(()=>{});
}
function uploadError(status, reason) {
    const detail = status === 413 ? '上传文件过大，单个文件不能超过 256 MiB。请减小文件后重新上传。' :
        reason === 'dimensions' ? '图片分辨率过大，长边不能超过 5760 像素，总像素不能超过 4096 × 4096。请降低分辨率后重新上传。' : null;
    if (detail) app.extensionManager?.toast?.add({severity:'error',summary:'上传失败',detail,life:10000});
}
const outputTypes = new Set();
app.registerExtension({name:'AccountManager.UploadExperience',
beforeRegisterNodeDef(_type, data) {
    if (data.output_node) outputTypes.add(data.name);
},
setup() {
    const preparedPrompts = new Map();
    const installed = registerRequestHook(api, 'uploads', 10,
        (route, options) => ['POST','PUT'].includes(options?.method?.toUpperCase()) && (route === '/prompt' || ingress(route)),
        async (original, route, options, ...extra) => {
        if (route === '/prompt' && options?.method?.toUpperCase() === 'POST' && typeof options.body === 'string') {
            options = await preparePrompt(api, options, outputTypes);
            const body = options.body;
            preparedPrompts.set(body, (preparedPrompts.get(body) || 0) + 1);
            try { return await original(route,options,...extra); }
            finally {
                const remaining = preparedPrompts.get(body) - 1;
                if (remaining) preparedPrompts.set(body,remaining);
                else preparedPrompts.delete(body);
            }
        }
        if (mediaRoute(route) && needsMedia(options.body)) options = {...options, body: await prepareMedia(options.body, options.signal)};
        const started = performance.now();
        const response = await original(route,options,...extra);
        report(response.headers.get('X-AM-Upload-ID'),{total_ms:performance.now()-started,
            before_request_ms:beforeRequest(options?.body,started),file_bytes:fileBytes(options?.body),transport:'fetch'});
        return response;
    });
    if (!installed) return;
    const nativeFetch = window.fetch;
    function action(method, input) {
        method = String(method).toUpperCase();
        if (!['POST','PUT'].includes(method)) return;
        const url = new URL(input instanceof Request ? input.url : input, location.href);
        const path = url.pathname.replace(/^\/api(?=\/)/,'');
        if (url.origin === location.origin && (routes.has(path) || path === '/prompt')) return {method,path};
    }
    // The dedicated staff origin checks the device, authenticated account, origin
    // and permission on each POST. Its upload paths do not use a port grant.
    async function authorize({method,path}, signal) {
        if (staff) return;
        const response = await nativeFetch.call(window, '/am/uploads/authorize', {
            method:'POST', credentials:'same-origin', redirect:'error', signal,
            headers:{'X-AM-Method':method,'X-AM-Path':path,'X-AM-Client':api.clientId || ''}
        });
        // Shared static files can reach older workers during a rolling upgrade.
        if ([204,404,405].includes(response.status)) return;
        if (!response.ok) throw new Error('Editor authorization failed');
        const {ticket} = await response.json();
        if (!ticket) throw new Error('Missing editor authorization');
        return ticket;
    }
    // Some extensions submit plain JSON directly instead of using api.fetchApi.
    window.fetch = async function(input, init) {
        const target = action(init?.method ?? input?.method, input);
        if (target && input instanceof Request && input.body && init?.body == null) {
            const signal = init?.signal ?? input.signal;
            const headers = new Headers(init?.headers ?? input.headers);
            if (target.path === '/prompt') {
                init = {...init, signal, headers, body:await input.text()};
            } else if (target.path !== '/upload/mask' && input.headers.get('Content-Type')?.startsWith('multipart/form-data')) {
                // The browser must generate a fresh boundary for the converted form.
                headers.delete('Content-Type');
                init = {...init, signal, headers, body:await input.formData()};
            }
        }
        if (target?.path === '/prompt' && typeof init?.body === 'string' && !preparedPrompts.has(init.body)) {
            init = await preparePrompt(api, init, outputTypes);
        }
        if (target && routes.has(target.path) && target.path !== '/upload/mask' && needsMedia(init?.body)) {
            init = {...init, body: await prepareMedia(init.body, init.signal)};
        }
        if (target) {
            const ticket = await authorize(target, init?.signal ?? input?.signal);
            if (ticket) {
                const headers = new Headers(init?.headers ?? input?.headers);
                headers.set('X-AM-Web-Grant', ticket);
                init = {...init, headers, redirect:'error'};
            }
        }
        const response = await nativeFetch.call(this, input, init);
        if (staff && target?.path === '/upload/image' && !response.ok) {
            uploadError(response.status, response.headers.get('X-AM-Image-Error'));
        }
        return response;
    };
    // VHS uses XHR directly and resolves its promise only on load.
    const metadata = new WeakMap(), open = XMLHttpRequest.prototype.open, send = XMLHttpRequest.prototype.send;
    const abort = XMLHttpRequest.prototype.abort;
    XMLHttpRequest.prototype.abort = function() {
        metadata.get(this)?.controller?.abort();
        return abort.call(this);
    };
    XMLHttpRequest.prototype.open = function(method,url,...rest) {
        metadata.get(this)?.controller?.abort();
        metadata.delete(this);
        const target = action(method,url);
        if (target) metadata.set(this,{target,media:mediaRoute(url)});
        return open.call(this,method,url,...rest);
    };
    XMLHttpRequest.prototype.send = function(body) {
        const data = metadata.get(this);
        if (data) {
            const controller = data.controller = new AbortController();
            (async () => {
                let converted = body;
                if (data.target.path === '/prompt' && typeof body === 'string') {
                    converted = (await preparePrompt(api, {body, signal:controller.signal}, outputTypes)).body;
                } else if (data.media && needsMedia(body)) {
                    converted = await prepareMedia(body, controller.signal);
                }
                const ticket = await authorize(data.target, controller.signal);
                if (controller.signal.aborted) return;
                if (ticket) this.setRequestHeader('X-AM-Web-Grant', ticket);
                sendPrepared.call(this, converted);
            })().catch(() => {
                if (controller.signal.aborted) return;
                for (const type of ['error', 'load', 'loadend']) this.dispatchEvent(new ProgressEvent(type));
            });
            return;
        }
        return sendPrepared.call(this, body);
    };
    function sendPrepared(body) {
        const data = metadata.get(this);
        if (data) {
            const start=performance.now(); let sent=null, sentBytes=null;
            const sentListener=()=>{sent=performance.now();};
            const progressListener=event=>{sentBytes=event.loaded;};
            this.upload.addEventListener('load',sentListener,{once:true});
            this.upload.addEventListener('progress',progressListener);
            this.addEventListener('loadend',()=>{
                this.upload.removeEventListener('load',sentListener);
                this.upload.removeEventListener('progress',progressListener);
                if (staff && data.target.path === '/upload/image' && this.status >= 400) {
                    uploadError(this.status, this.getResponseHeader('X-AM-Image-Error'));
                }
                report(this.getResponseHeader('X-AM-Upload-ID'),{transport:'xhr',file_bytes:fileBytes(body),
                    before_request_ms:beforeRequest(body,start),sent_body_bytes:sentBytes,
                    total_ms:performance.now()-start,send_ms:sent===null?null:sent-start,
                    wait_response_ms:sent===null?null:performance.now()-sent});
            },{once:true});
        }
        return send.call(this,body);
    };
}});
