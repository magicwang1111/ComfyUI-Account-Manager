import createFFmpegCore from './ffmpeg-core.mjs';

// A single-use worker releases the entire WASM heap after every conversion.
self.onmessage = async ({data: file}) => {
    try {
        const core = await createFFmpegCore();
        const fs = core.FS;
        fs.mkdir('/input');
        fs.mount(fs.filesystems.WORKERFS, {blobs: [{name: 'source', data: file}]}, '/input');
        core.setProgress(({progress}) => {
            if (progress >= 0 && progress <= 1) self.postMessage({progress});
        });
        const scale = "scale=w='min(1024,iw)':h='min(1024,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2";
        const status = core.exec('-v', 'error', '-i', '/input/source', '-map', '0:V:0', '-map', '0:a?',
            '-vf', "fps='if(gt(source_fps,0),min(source_fps,24),24)'," + scale, '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'veryfast',
            '-crf', '23', '-threads', '1', '-c:a', 'aac', '-b:a', '128k', '-movflags', '+faststart', 'result.mp4');
        if (status !== 0) throw new Error('encode failed');
        const bytes = fs.readFile('result.mp4');
        if (!bytes.length) throw new Error('empty video');
        self.postMessage({bytes}, [bytes.buffer]);
    } catch {
        self.postMessage({failed: true});
    }
};
