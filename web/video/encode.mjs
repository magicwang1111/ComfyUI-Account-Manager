import createFFmpegCore from './ffmpeg-core.mjs';

// A single-use worker releases the entire WASM heap after every conversion.
self.onmessage = async ({data}) => {
    const {file, budget} = data instanceof File ? {file:data} : data;
    try {
        const core = await createFFmpegCore();
        const fs = core.FS;
        fs.mkdir('/input');
        fs.mount(fs.filesystems.WORKERFS, {blobs: [{name: 'source', data: file}]}, '/input');
        const scale = "scale=w='min(1024,iw)':h='min(1024,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2";
        // Constrain bitrate, never truncate the stream with -fs or -t.
        const rate = budget ? Math.max(64, Math.floor(budget.bytes * 8 * .88 / budget.seconds / 1000) - 96) : 0;
        const limits = budget ? ['-maxrate', `${rate}k`, '-bufsize', `${Math.min(rate, 1024)}k`] : [];
        const status = core.exec('-v', 'error', '-i', '/input/source', '-map', '0:V:0', '-map', budget ? '0:a:0?' : '0:a?',
            '-vf', "fps='if(gt(source_fps,0),min(source_fps,24),24)'," + scale, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'veryfast',
            '-crf', '23', ...limits, '-threads', '1', '-c:a', 'aac', '-b:a', budget ? '96k' : '128k', '-movflags', '+faststart', 'result.mp4');
        if (status !== 0) throw new Error('encode failed');
        const bytes = fs.readFile('result.mp4');
        if (!bytes.length || (budget && bytes.length > budget.bytes)) throw new Error('empty video');
        self.postMessage({bytes}, [bytes.buffer]);
    } catch {
        self.postMessage({failed: true});
    }
};
