// The server accepts a YuNet match OR a contiguous skin region. If this
// sufficient condition fails, leave the whole job to its original verifier.
function confirmed(pixels, width, height, [x,y,w,h]) {
    const left=Math.max(0,x), top=Math.max(0,y);
    const dx=Math.min(width,x+w)-left, dy=Math.min(height,y+h)-top;
    if (dx<=0 || dy<=0) return false;
    const mask=new Uint8Array(dx*dy);
    for (let j=0;j<dy;j++) for (let i=0;i<dx;i++) {
        const k=4*((top+j)*width+left+i);
        const r=pixels[k],g=pixels[k+1],b=pixels[k+2];
        const l=.299*r+.587*g+.114*b, cr=(r-l)*.713+128, cb=(b-l)*.564+128;
        mask[j*dx+i]=l>=40 && cr>=133 && cr<=173 && cb>=77 && cb<=127;
    }
    let count=0;
    for (let j=0;j<dy;j++) for (let i=0;i<dx;i++) {
        const k=j*dx+i;
        if (mask[k] && (!i || mask[k-1]) && (i===dx-1 || mask[k+1]) &&
            (!j || mask[k-dx]) && (j===dy-1 || mask[k+dx])) count++;
    }
    return count>=.25*mask.length;
}

// Accept uninterrupted tracks only. Ambiguity, missing faces and crossings
// defer to the full server pipeline instead of guessing or masking bystanders.
export function track(previous, detections, pixels, width, height, crossCheck) {
    const boxes=detections.map(({boundingBox:b})=>[b.originX,b.originY,b.width,b.height]);
    if (!boxes.length || boxes.length>8 || (previous && previous.length!==boxes.length)) return null;
    const seen=new Set();
    for (const box of boxes) {
        const [x,y,w,h]=box;
        if (!box.every(Number.isInteger) || w<10 || h<10 || x+w<=0 || y+h<=0 || x>=width || y>=height) return null;
        if (crossCheck && !confirmed(pixels,width,height,box)) return null;
        if (!previous) continue;
        const matches=previous.filter(([a,b,c,d])=>
            Math.abs(a+c/2-x-w/2)+Math.abs(b+d/2-y-h/2)<=1.5*Math.max(c,d));
        if (matches.length!==1 || seen.has(matches[0])) return null;
        seen.add(matches[0]);
    }
    return boxes;
}

// Separable box blur with replicated borders, matching the original crop radius.
function pass(src,dst,start,lines,size,step,stride,r) {
    for (let line=0;line<lines;line++) for (let c=0;c<3;c++) {
        const base=start+line*stride+c;
        let sum=src[base]*(r+1);
        for (let i=1;i<=r;i++) sum+=src[base+i*step];
        for (let i=0;i<size;i++) {
            dst[base+i*step]=Math.round(sum/(2*r+1));
            sum+=src[base+Math.min(size-1,i+r+1)*step]-src[base+Math.max(0,i-r)*step];
        }
    }
}
export function blur(pixels,tmp,width,height,[x,y,w,h],pad) {
    const left=Math.max(0,x-Math.floor(w*pad)), top=Math.max(0,y-Math.floor(h*pad*1.4));
    const dx=Math.min(width,x+w+Math.floor(w*pad))-left, dy=Math.min(height,y+h+Math.floor(h*pad))-top;
    if (Math.min(dx,dy)<5) throw Error('clipped');
    const r=Math.max(4,Math.floor(Math.min(dx,dy)/4)), start=4*(top*width+left);
    pass(pixels,tmp,start,dy,dx,4,4*width,r);
    pass(tmp,pixels,start,dx,dy,4*width,4,r);
}
