import createFFmpegCore from './ffmpeg-core.mjs';

async function duration(file) {
    const {default:factory} = await import('./mediainfo.mjs');
    const info = await factory({format:'object',locateFile:()=>new URL('./MediaInfoModule.wasm',import.meta.url).href});
    try {
        const {media} = await info.analyzeData(file.size, async (n,i)=>new Uint8Array(await file.slice(i,i+n).arrayBuffer()));
        return Number(media.track.find(t=>t['@type']==='General')?.Duration);
    } finally { info.close(); }
}

// A single-use worker releases the entire WASM heap after every conversion.
self.onmessage = async ({data}) => {
    const {file, budget} = data instanceof File ? {file:data} : data;
    try {
        const seconds = budget?.seconds || (budget ? await duration(file).catch(()=>0) : 0);
        const core = await createFFmpegCore();
        const fs = core.FS;
        fs.mkdir('/input');
        fs.mount(fs.filesystems.WORKERFS, {blobs: [{name: 'source', data: file}]}, '/input');
        const scale = "scale=w='min(1024,iw)':h='min(1024,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2";
        // Constrain bitrate, never truncate the stream with -fs or -t.
        for (const factor of [.88, .66]) {
            const kbps = seconds > 0 && budget ? Math.floor(budget.bytes * 8 * factor / seconds / 1000) : 0;
            const audio = kbps && kbps < 400 ? 48 : 96;
            const rate = Math.max(32, kbps - audio);
            const limits = kbps ? ['-maxrate', `${rate}k`, '-bufsize', `${Math.min(rate, 1024)}k`] : [];
            const status = core.exec('-v', 'error', '-i', '/input/source', '-map', '0:V:0', '-map', '0:a:0?',
                '-vf', "fps='if(gt(source_fps,0),min(source_fps,24),24)'," + scale, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'veryfast',
                '-crf', factor === .88 ? '23' : '30', ...limits, '-threads', '1', '-c:a', 'aac', '-b:a', `${audio}k`, '-movflags', '+faststart', 'result.mp4');
            if (status !== 0) throw new Error('encode failed');
            const bytes = fs.readFile('result.mp4');
            if (bytes.length && (!budget || bytes.length <= budget.bytes)) {
                self.postMessage({bytes}, [bytes.buffer]);
                return;
            }
            fs.unlink('result.mp4');
            core.reset();
        }
        throw new Error('size limit');
    } catch {
        self.postMessage({failed: true});
    }
};
