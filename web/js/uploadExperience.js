import { app } from '/scripts/app.js';
import { api } from '/scripts/api.js';

const routes = new Set(['/upload/image','/upload/mask','/easyuse/upload/csv','/assets']);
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
app.registerExtension({name:'AccountManager.UploadExperience',setup() {
    const original = api.fetchApi.bind(api);
    api.fetchApi = async function(route, options) {
        if (!ingress(route) || !['POST','PUT'].includes((options?.method||'GET').toUpperCase())) return original(route,options);
        const started = performance.now();
        const response = await original(route,options);
        report(response.headers.get('X-AM-Upload-ID'),{total_ms:performance.now()-started,
            before_request_ms:beforeRequest(options?.body,started),file_bytes:fileBytes(options?.body),transport:'fetch'});
        return response;
    };
    // VHS uses XHR directly: observe only audited same-origin ingress routes.
    const metadata = new WeakMap(), open = XMLHttpRequest.prototype.open, send = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function(method,url,...rest) {
        metadata.delete(this);
        if (['POST','PUT'].includes(String(method).toUpperCase()) && ingress(url)) metadata.set(this,{});
        return open.call(this,method,url,...rest);
    };
    XMLHttpRequest.prototype.send = function(body) {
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
                report(this.getResponseHeader('X-AM-Upload-ID'),{transport:'xhr',file_bytes:fileBytes(body),
                    before_request_ms:beforeRequest(body,start),sent_body_bytes:sentBytes,
                    total_ms:performance.now()-start,send_ms:sent===null?null:sent-start,
                    wait_response_ms:sent===null?null:performance.now()-sent});
            },{once:true});
        }
        return send.call(this,body);
    };
}});
