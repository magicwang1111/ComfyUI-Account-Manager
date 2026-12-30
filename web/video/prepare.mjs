import { image, fitImage } from './image.mjs?v=4';
const video = file => file instanceof File && (file.type.startsWith('video/') ||
    /\.(mp4|m4v|mov|webm|mkv|avi|mts|m2ts|flv|wmv|3gp|mpg|mpeg|ts)$/i.test(file.name));
export const staff = new URL(import.meta.url).pathname.startsWith('/extensions/am114/ingest-');
const convertImage = file => !staff && image(file);
const durations = new WeakMap();
export const encodedSeconds = file => durations.get(file);
const prepared = new WeakSet();
let queue = Promise.resolve();

export function needsMedia(body) {
    return body instanceof FormData && !prepared.has(body) && [...body.values()].some(f => video(f) || convertImage(f));
}

export async function mediaLimits(signal) {
    const response = await fetch('/am/uploads/limits', {signal, cache:'no-store'});
    if ([404,405].includes(response.status)) return {image:3*1024**2, video:15*1024**2};
    if (!response.ok) throw new Error('无法读取上传限制，请重试');
    return response.json();
}

async function convert(file, signal, budget) {
    signal?.throwIfAborted();
    let worker, abort;
    try {
        worker = new Worker(new URL('./encode.mjs?v=6', import.meta.url), {type:'module'});
        const {bytes, seconds} = await new Promise((resolve, reject) => {
            abort = () => reject(signal.reason);
            signal?.addEventListener('abort', abort, {once:true});
            worker.onerror = () => reject(new Error('worker'));
            worker.onmessage = ({data}) => {
                if (data.bytes) resolve(data);
                else if (data.durationError) reject(new Error(`压缩后视频时长须在 ${budget.range.min} 至 ${budget.range.max} 秒之间，请调整素材`));
                else if (data.failed) reject(new Error('视频压缩失败，请缩短时长后重试'));
            };
            worker.postMessage({file, budget});
        });
        const output = new File([bytes], file.name.replace(/\.[^.]*$/, '') + '.mp4', {type:'video/mp4'});
        if (seconds) durations.set(output, seconds);
        return output;
    } finally {
        worker?.terminate();
        if (abort) signal?.removeEventListener('abort', abort);
    }
}

export function prepareMedia(body, signal, budget) {
    const entries = [...body];
    const run = queue.then(async () => {
        const limits = budget?.limits || await mediaLimits(signal);
        const result = new FormData();
        for (const [key, value] of entries) {
            signal?.throwIfAborted();
            if (video(value)) {
                const bytes = Math.min(limits.video, budget?.bytes ?? Infinity);
                const ready = await convert(value, signal, {bytes, seconds:budget?.seconds, range:budget?.range});
                if (ready.size > bytes) throw new Error('视频超过体积上限，请缩短时长后重试');
                result.append(key, ready);
            } else if (convertImage(value)) result.append(key, await fitImage(value, Math.min(limits.image, budget?.bytes ?? Infinity), limits));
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
export async function maskedUpload(file, signal) {
    const body=new FormData();
    body.append('image',file);
    if (video(file)) {
        const limits = await mediaLimits(signal);
        if (file.size > limits.video) return prepareMedia(body, signal, {limits});
    }
    prepared.add(body);
    return body;
}
