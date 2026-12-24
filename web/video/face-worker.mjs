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
import {track,maskFace} from './face-track.mjs?v=2';

// Store only masked YUV420 frames for the encoder. Convert four pixels at a
// time, averaging chroma over each 2x2 block (BT.601 limited range).
function pack420(src,width,height,out) {
    const area=width*height;
    let u=area, v=area+area/4;
    for (let y=0;y<height;y+=2) for (let x=0;x<width;x+=2) {
        let r=0,g=0,b=0;
        for (let row=0;row<2;row++) for (let col=0;col<2;col++) {
            const n=(y+row)*width+x+col, k=4*n;
            const red=src[k], green=src[k+1], blue=src[k+2];
            out[n]=16+((66*red+129*green+25*blue+128)>>8);
            r+=red; g+=green; b+=blue;
        }
        out[u++]=128+((-38*r-74*g+112*b+512)>>10);
        out[v++]=128+((112*r-94*g-18*b+512)>>10);
    }
    return new Blob([out]);
}

// Mirror the local caption node using numeric crop/blur/overlay regions only.
function captionFilter(boxes=[],width,height) {
    if (!boxes.length) return ['-map','0:V:0'];
    const steps=[];
    let last='0:v:0';
    for (const [i,box] of boxes.entries()) {
        if (box.length!==4 || !box.every(Number.isSafeInteger)) throw Error('box');
        let [x,y,w,h]=box;
        x=Math.max(0,x); y=Math.max(0,y);
        w=Math.min(w,width-x); h=Math.min(h,height-y);
        if (w<4 || h<4) throw Error('bounds');
        x-=x%2; y-=y%2; w-=w%2; h-=h%2;
        const luma=Math.min(19,Math.min(w,h)/2-1);
        const chroma=Math.min(19,Math.floor(Math.min(w,h)/4)-1);
        steps.push(`[${last}]split[m${i}][c${i}];[c${i}]crop=${w}:${h}:${x}:${y},`+
            `boxblur=lr=${luma}:lp=5:cr=${chroma}:cp=5[b${i}];[m${i}][b${i}]overlay=${x}:${y}[o${i}]`);
        last=`o${i}`;
    }
    return ['-filter_complex',steps.join(';'),'-map',`[${last}]`];
}

async function run({file,width,height,frames,fps,settings}) {
    const frameSize=width*height*4;
    if (!Number.isSafeInteger(frames) || frames<2 || frames>360 || width*height*1.5*frames>384*1024**2 ||
        ![width,height].every(n=>Number.isInteger(n)&&n>0&&n<=1024&&n%2===0) || !(fps>0&&fps<=24)) throw Error('budget');
    const det=await detector(settings.min_confidence);
    const core=await createFFmpegCore(), fs=core.FS;
    const image=new ImageData(width,height), pixels=image.data, tmp=new Uint8Array(frameSize);
    const canvas=new OffscreenCanvas(width,height),ctx=canvas.getContext('2d');
    const packed=new Uint8Array(width*height*1.5);
    const parts=[];
    let previous, offset=0, failed=false;
    function consume() {
        ctx.putImageData(image,0,0);
        const boxes=track(previous,det.detect(canvas).detections,pixels,width,height,settings.cross_check);
        if (!boxes || parts.length>=frames) throw Error('uncertain');
        for (const box of boxes) maskFace(pixels,tmp,width,height,box,settings.pad,settings.fill);
        parts.push(pack420(pixels,width,height,packed));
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
    const status=core.exec('-v','error','-i','/source/video',...captionFilter(settings.captions,width,height),'-vsync','0','-frames:v',String(frames+1),
        '-pix_fmt','rgba','-f','rawvideo','/dev/frames');
    det.close();
    if (status || failed || offset || parts.length!==frames) throw Error('incomplete');
    core.reset();
    fs.mkdir('/masked');
    fs.mount(fs.filesystems.WORKERFS,{blobs:[{name:'yuv',data:new Blob(parts)}]},'/masked');
    parts.length=0;
    if (core.exec('-v','error','-f','rawvideo','-pix_fmt','yuv420p','-s',`${width}x${height}`,'-r',String(fps),
        '-i','/masked/yuv','-i','/source/video','-map','0:v','-map','1:a?','-c:v','libx264','-preset','veryfast',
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
