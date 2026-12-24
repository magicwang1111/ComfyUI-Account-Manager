// Offline prototype only. No automatic replacement of protected workflow inputs.
export function fillGaps(frames, gap = 5) {
    const output = frames.map(() => []), used = frames.map(() => new Set());
    for (let i=0; i<frames.length; i++) for (const [j,box] of frames[i].entries()) {
        if (used[i].has(j)) continue;
        used[i].add(j);
        let last = i, prev = box;
        output[i].push(box);
        for (let k=i+1; k<frames.length && k-last<=gap+1; k++) {
            const [x,y,w,h] = prev;
            let best = -1, distance = Math.max(w,h)*1.5;
            for (const [m,[a,b,c,d]] of frames[k].entries()) {
                if (used[k].has(m)) continue;
                const delta = Math.abs(a+c/2-x-w/2)+Math.abs(b+d/2-y-h/2);
                if (delta < distance) { best=m; distance=delta; }
            }
            if (best<0) continue;
            used[k].add(best);
            const next = frames[k][best];
            for (let t=last+1; t<=k; t++) {
                output[t].push(next.slice(0,4).map((v,n)=>Math.round(prev[n]+(v-prev[n])*(t-last)/(k-last))));
            }
            last=k; prev=next;
        }
    }
    return output;
}

export function maskFrame(canvas, boxes, pad=.35) {
    const ctx=canvas.getContext('2d');
    for (const [x,y,w,h] of boxes) {
        const left=Math.max(0,Math.floor(x-w*pad)), top=Math.max(0,Math.floor(y-h*pad*1.4));
        const right=Math.min(canvas.width,Math.ceil(x+w*(1+pad)));
        const bottom=Math.min(canvas.height,Math.ceil(y+h*(1+pad)));
        ctx.save();
        ctx.fillStyle='#000';
        ctx.fillRect(left,top,right-left,bottom-top);
        ctx.restore();
    }
}

// Compare covered pixels of each reference face, even when multiple faces overlap.
export function compare(raw, reference) {
    if (raw.length!==reference.length || !raw.length) throw Error('Unaligned clips');
    const canvas=document.createElement('canvas');
    canvas.width=576; canvas.height=1024;
    const ctx=canvas.getContext('2d',{willReadFrequently:true});
    return [raw,fillGaps(raw)].map(series=>{
        const stats={frames:series.length, countMismatch:0, refBoxes:0, uncovered:0, extraFrames:0};
        series.forEach((boxes,i)=>{
            const targets=reference[i];
            stats.countMismatch+=Number(boxes.length!==targets.length);
            stats.extraFrames+=Number(boxes.length>targets.length);
            ctx.clearRect(0,0,canvas.width,canvas.height);
            maskFrame(canvas,boxes);
            for (const [x,y,w,h] of targets) {
                const left=Math.max(0,x),top=Math.max(0,y);
                const width=Math.min(x+w,canvas.width)-left, height=Math.min(y+h,canvas.height)-top;
                if (width<=0 || height<=0) continue;
                const {data}=ctx.getImageData(left,top,width,height);
                let visible=0;
                for (let n=3;n<data.length;n+=4) if (!data[n]) visible++;
                stats.refBoxes++;
                if (visible) stats.uncovered++;
            }
        });
        return stats;
    });
}
