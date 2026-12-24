import { image, fitImage } from './image.mjs';
const video = file => file instanceof File && (file.type.startsWith('video/') ||
    /\.(mp4|m4v|mov|webm|mkv|avi|mts|m2ts|flv|wmv|3gp|mpg|mpeg|ts)$/i.test(file.name));
const prepared = new WeakSet();
let queue = Promise.resolve();

export function needsMedia(body) {
    return body instanceof FormData && !prepared.has(body) && [...body.values()].some(f => video(f) || image(f));
}

async function convert(file, signal, budget) {
    signal?.throwIfAborted();
    let worker, abort;
    try {
        worker = new Worker(new URL('./encode.mjs?v=3', import.meta.url), {type:'module'});
        const bytes = await new Promise((resolve, reject) => {
            abort = () => reject(signal.reason);
            signal?.addEventListener('abort', abort, {once:true});
            worker.onerror = () => reject(new Error('worker'));
            worker.onmessage = ({data}) => {
                if (data.bytes) resolve(data.bytes);
                else if (data.failed) reject(new Error('encode'));
            };
            worker.postMessage({file, budget});
        });
        return new File([bytes], file.name.replace(/\.[^.]*$/, '') + '.mp4', {type:'video/mp4'});
    } finally {
        worker?.terminate();
        if (abort) signal?.removeEventListener('abort', abort);
    }
}

export function prepareMedia(body, signal, budget) {
    const entries = [...body];
    const run = queue.then(async () => {
        const result = new FormData();
        for (const [key, value] of entries) {
            signal?.throwIfAborted();
            if (video(value)) result.append(key, await convert(value, signal, budget));
            else if (image(value)) result.append(key, await fitImage(value));
            else result.append(key, value);
        }
        prepared.add(result);
        return result;
    });
    queue = run.catch(() => {});
    return run;
}

// The face worker has already encoded this video. The normal authorization
// and server-side media checks still apply to the upload.
export function maskedUpload(file) {
    const body=new FormData();
    body.append('image',file);
    prepared.add(body);
    return body;
}
