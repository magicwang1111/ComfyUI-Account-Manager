import {FaceDetector} from './vision/vision.mjs';
import createFFmpegCore from './ffmpeg-core.mjs';
const asset = name => new URL('./vision/'+name,import.meta.url).href;
export async function detector(confidence) {
    const response = await fetch(asset('full.tflite?v=3698b18f'), {cache:'force-cache',mode:'same-origin'});
    if (!response.ok) throw Error('model');
    const modelAssetBuffer = new Uint8Array(await response.arrayBuffer());
    if (modelAssetBuffer.length !== 1083786) throw Error('model size');
    return FaceDetector.createFromOptions({wasmLoaderPath:asset('runtime.mjs?v=035'),
        wasmBinaryPath:asset('runtime.wasm?v=035')}, {baseOptions:{modelAssetBuffer},minDetectionConfidence:confidence});
}
import {track,blur} from './face-track.mjs';

async function run({file,width,height,frames,fps,settings}) {
    const frameSize=width*height*4;
    if (!Number.isSafeInteger(frames) || frames<2 || frameSize*frames>384*1024**2 ||
        ![width,height].every(n=>Number.isInteger(n)&&n>0&&n<=1024&&n%2===0) || !(fps>0&&fps<=24)) throw Error('budget');
    const det=await detector(settings.min_confidence);
    const core=await createFFmpegCore(), fs=core.FS;
    const image=new ImageData(width,height), pixels=image.data, tmp=new Uint8Array(frameSize);
    const canvas=new OffscreenCanvas(width,height),ctx=canvas.getContext('2d');
    const parts=[];
    let previous, offset=0, failed=false;
    function consume() {
        ctx.putImageData(image,0,0);
        const boxes=track(previous,det.detect(canvas).detections,pixels,width,height,settings.cross_check);
        if (!boxes || parts.length>=frames) throw Error('uncertain');
        for (const box of boxes) blur(pixels,tmp,width,height,box,settings.pad);
        parts.push(new Blob([pixels]));
        previous=boxes;
    }
    fs.mkdir('/source');
    fs.mount(fs.filesystems.WORKERFS,{blobs:[{name:'video',data:file}]},'/source');
    // Stream decoded RGBA out of the WASM heap one frame at a time.
    const dev=fs.makedev(81,0);
    fs.registerDevice(dev,{write(stream,buffer,pos,length) {
        if (failed) return length;
        try {
            let left=length;
            while (left) {
                const n=Math.min(frameSize-offset,left);
                pixels.set(new Uint8Array(buffer.buffer,buffer.byteOffset+pos,n),offset);
                left-=n; pos+=n; offset+=n;
                if (offset===frameSize) {consume();offset=0;}
            }
        } catch {failed=true;parts.length=0;}
        return length;
    }});
    fs.mkdev('/dev/frames',dev);
    const status=core.exec('-v','error','-i','/source/video','-map','0:V:0','-vsync','0','-frames:v',String(frames+1),
        '-pix_fmt','rgba','-f','rawvideo','/dev/frames');
    det.close();
    if (status || failed || offset || parts.length!==frames) throw Error('incomplete');
    core.reset();
    fs.mkdir('/masked');
    fs.mount(fs.filesystems.WORKERFS,{blobs:[{name:'rgba',data:new Blob(parts)}]},'/masked');
    parts.length=0;
    if (core.exec('-v','error','-f','rawvideo','-pix_fmt','rgba','-s',`${width}x${height}`,'-r',String(fps),
        '-i','/masked/rgba','-i','/source/video','-map','0:v','-map','1:a?','-c:v','libx264','-preset','veryfast',
        '-threads','1','-crf','18','-pix_fmt','yuv420p','-c:a','copy','-movflags','+faststart','masked.mp4')) throw Error('encode');
    const bytes=fs.readFile('masked.mp4');
    if (!bytes.length) throw Error('empty');
    return {bytes,faces:previous.length};
}
self.onmessage=async ({data})=>{
    try {
        const {bytes,faces}=await run(data);
        self.postMessage({bytes,faces},[bytes.buffer]);
    } catch {self.postMessage({failed:true});}
};
