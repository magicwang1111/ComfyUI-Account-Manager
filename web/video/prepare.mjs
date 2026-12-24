import { image, fitImage } from './image.mjs';
const video = file => file instanceof File && (file.type.startsWith('video/') ||
    /\.(mp4|m4v|mov|webm|mkv|avi|mts|m2ts|flv|wmv|3gp|mpg|mpeg|ts)$/i.test(file.name));
const prepared = new WeakSet();
let queue = Promise.resolve();

export function needsMedia(body) {
    return body instanceof FormData && !prepared.has(body) && [...body.values()].some(f => video(f) || image(f));
}

function notice() {
    const el = document.createElement('div');
    el.setAttribute('role', 'status');
    el.style.cssText = 'position:fixed;top:24px;left:50%;transform:translateX(-50%);z-index:2147483647;padding:14px 18px;color:#f7fafc;background:#17252e;border:1px solid #518c91;border-radius:10px;box-shadow:0 5px 20px #0006;font:14px/1.6 system-ui;max-width:90vw';
    document.body.append(el);
    return el;
}

async function convert(file, signal) {
    signal?.throwIfAborted();
    const el = notice();
    const label = '正在本机压缩视频 · 长边最多 1024 像素 · 最高 24 fps';
    el.textContent = label;
    let worker, abort;
    try {
        worker = new Worker(new URL('./encode.mjs', import.meta.url), {type:'module'});
        const bytes = await new Promise((resolve, reject) => {
            abort = () => reject(signal.reason);
            signal?.addEventListener('abort', abort, {once:true});
            worker.onerror = () => reject(new Error('worker'));
            worker.onmessage = ({data}) => {
                if (data.bytes) resolve(data.bytes);
                else if (data.failed) reject(new Error('encode'));
                else el.textContent = `${label} · ${Math.round(data.progress * 100)}%`;
            };
            worker.postMessage(file);
        });
        el.remove();
        return new File([bytes], file.name.replace(/\.[^.]*$/, '') + '.mp4', {type:'video/mp4'});
    } catch (error) {
        if (signal?.aborted) el.remove();
        else {
            el.textContent = '本机视频处理失败，未上传原片。请检查浏览器内存，或先在本机转为 H.264 MP4 后重试。';
            setTimeout(() => el.remove(), 12000);
        }
        throw error;
    } finally {
        worker?.terminate();
        if (abort) signal?.removeEventListener('abort', abort);
    }
}

export function prepareMedia(body, signal) {
    const entries = [...body];
    const run = queue.then(async () => {
        const result = new FormData();
        for (const [key, value] of entries) {
            signal?.throwIfAborted();
            if (video(value)) result.append(key, await convert(value, signal));
            else if (image(value)) {
                try { result.append(key, await fitImage(value)); }
                catch (error) {
                    const el = notice();
                    el.textContent = '本机图片处理失败，未上传。请将图片宽高调整为 256 到 5760 像素，动图请先在本机处理。';
                    setTimeout(() => el.remove(), 12000);
                    throw error;
                }
            } else result.append(key, value);
        }
        prepared.add(result);
        return result;
    });
    queue = run.catch(() => {});
    return run;
}
