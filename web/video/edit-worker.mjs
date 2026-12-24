// No graph-provided strings are passed to FFmpeg. All filter arguments are
// assembled from validated numeric fields, using fixed input/output names.
import createCore from './ffmpeg-core.mjs';
import factory from './mediainfo.mjs';

function requireValue(ok) {
    if (!ok) throw Error('Unsupported media edit');
}

async function probe(blob) {
    const info=await factory({format:'object',locateFile:()=>new URL('./MediaInfoModule.wasm',import.meta.url).href});
    try {
        const {media}=await info.analyzeData(blob.size,async(n,i)=>new Uint8Array(await blob.slice(i,i+n).arrayBuffer()));
        const tracks=kind=>media.track.filter(t=>t['@type']===kind);
        const videos=tracks('Video'), audios=tracks('Audio');
        requireValue(videos.length<=1 && audios.length<=1);
        return {video:videos[0],audio:audios[0],seconds:Number(tracks('General')[0].Duration)};
    } finally { info.close(); }
}

// Match Python round() at half-sample boundaries, including negative times.
function nearest(n) {
    const lo=Math.floor(n);
    return n-lo===.5 ? lo+Math.abs(lo%2) : Math.round(n);
}

function audioPlan({audio,seconds},edit) {
    const rate=Number(audio?.SamplingRate), channels=Number(audio?.Channels);
    requireValue(rate>0 && rate<=192000 && channels>0 && channels<=8);
    const {start_index=0,duration=seconds}=edit.trim||{};
    requireValue(Number.isFinite(start_index) && Number.isFinite(duration) && duration>0);
    const total=Number(audio.SamplingCount);
    // Lossy files can have different padding after decoding. Only count from
    // the end when an exact uncompressed sample count is available.
    if (start_index<0) requireValue(audio.Format==='PCM' && Number.isSafeInteger(total));
    const first=Math.max(0,nearest(start_index*rate)+(start_index<0?total:0));
    const count=nearest(duration*rate);
    requireValue(Number.isSafeInteger(first) && Number.isSafeInteger(count) && count>0 && count*channels*4<=48*1024**2);
    const filter=edit.trim ? ['-af',`atrim=start_sample=${first}:end_sample=${first+count},asetpts=PTS-STARTPTS`] : [];
    return {name:'clip.wav',args:['-map','0:a:0',...filter,'-c:a','pcm_f32le'],check(out){
        const a=out.audio;
        requireValue(!out.video && a?.Format==='PCM' && Number(a.SamplingRate)===rate && Number(a.Channels)===channels);
        const expected=audio.Format==='PCM' && Number.isSafeInteger(total) ? Math.min(count,total-first) : count;
        if (edit.trim && audio.Format==='PCM') requireValue(Number(a.SamplingCount)===expected);
        if (edit.trim) requireValue(Number(a.SamplingCount)>0 && Number(a.SamplingCount)<=count);
    }};
}

function videoPlan({video:v,audio,seconds},edit) {
    requireValue(v && v.FrameRate_Mode==='CFR' && !Number(v.Rotation||0) && Number(v.PixelAspectRatio||1)===1);
    const fps=Number(v.FrameRate);
    let w=Number(v.Width), h=Number(v.Height);
    requireValue(w>0 && h>0 && w*h<=4096*2160 && fps>0 && fps<=120);
    const {start_time=0,duration=0,strict_duration=false}=edit.trim||{};
    requireValue(Number.isFinite(start_time) && Number.isFinite(duration) && duration>=0 && typeof strict_duration==='boolean');
    const start=start_time<0 ? Math.max(0,seconds+start_time) : start_time;
    const available=seconds-start;
    requireValue(available>0 && (!strict_duration || duration<=available));
    const length=duration ? Math.min(duration,available) : available;
    requireValue(length>=1/Math.min(fps,24) && length<=120);
    const filters=[];
    if (edit.crop) {
        let {x,y,width,height}=edit.crop;
        requireValue([x,y,width,height].every(Number.isSafeInteger) && width>0 && height>0);
        const even=n=>n-n%2;
        x=even(Math.max(0,Math.min(x,w-1))); y=even(Math.max(0,Math.min(y,h-1)));
        w=even(Math.min(w-x,width)); h=even(Math.min(h-y,height));
        requireValue(w>=2 && h>=2);
        filters.push(`crop=${w}:${h}:${x}:${y}`);
    }
    if (fps>24) filters.push('fps=24');
    const scale=Math.max(w,h)>1024;
    if (scale) filters.push('scale=1024:1024:force_original_aspect_ratio=decrease:force_divisible_by=2');
    const copy=!filters.length && !edit.trim && edit.silent;
    const args=['-map','0:V:0'];
    if (edit.trim) args.push('-t',String(length));
    if (filters.length) args.push('-vf',filters.join(','));
    args.push(...(copy ? ['-c:v','copy'] : ['-c:v','libx264','-threads','1','-preset','veryfast','-crf','18','-pix_fmt','yuv420p']));
    if (edit.silent || !audio) args.push('-an');
    else args.push('-map','0:a:0','-c:a','aac','-b:a','160k');
    args.push('-movflags','+faststart');
    return {name:'clip.mp4',seek:start ? ['-ss',String(start)] : [],args,check(out){
        const result=out.video;
        requireValue(result && result.Width>0 && result.Height>0 && Math.max(result.Width,result.Height)<=1024 &&
            result.FrameRate>0 && result.FrameRate<=24 && Math.abs(result.FrameRate-Math.min(fps,24))<.01);
        requireValue(scale ? Math.abs(result.Width*h-result.Height*w)<=2*Math.max(w,h) : result.Width===w && result.Height===h);
        const tolerance=1/result.FrameRate+.002;
        requireValue(Math.abs(result.Duration-length)<=tolerance && Boolean(out.audio)===Boolean(audio && !edit.silent));
        if (out.audio) requireValue(Math.abs(out.audio.Duration-result.Duration)<=tolerance);
    }};
}

self.onmessage=async ({data:{file,edit}})=>{
    try {
        const meta=await probe(file);
        requireValue(meta.seconds>0 && meta.seconds<=1800);
        const plan=edit.audio ? audioPlan(meta,edit) : videoPlan(meta,edit);
        const core=await createCore();
        const fs=core.FS;
        fs.mkdir('/input');
        fs.mount(fs.filesystems.WORKERFS,{blobs:[{name:'source',data:file}]},'/input');
        requireValue(core.exec('-v','error',...(plan.seek||[]),'-i','/input/source',...plan.args,'-fs','54525952',plan.name)===0);
        const bytes=fs.readFile(plan.name);
        requireValue(bytes.length>0 && bytes.length<50*1024**2);
        plan.check(await probe(new Blob([bytes])));
        self.postMessage({bytes},[bytes.buffer]);
    } catch { self.postMessage({failed:true}); }
};
