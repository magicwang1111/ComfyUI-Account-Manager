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
function pass(src,dst,start,lines,size,step,stride,r,circle=null) {
    for (let line=0;line<lines;line++) for (let c=0;c<3;c++) {
        const base=start+line*stride+c;
        let sum=src[base]*(r+1);
        for (let i=1;i<=r;i++) sum+=src[base+i*step];
        for (let i=0;i<size;i++) {
            if (!circle || (line-circle[0])**2+(i-circle[1])**2<=circle[2]**2)
                dst[base+i*step]=Math.round(sum/(2*r+1));
            sum+=src[base+Math.min(size-1,i+r+1)*step]-src[base+Math.max(0,i-r)*step];
        }
    }
}
export const fills=['blur','black','white','blur_circle','black_circle','white_circle'];
export function maskFace(pixels,tmp,width,height,[x,y,w,h],pad,fill='blur') {
    if (!fills.includes(fill)) throw Error('unknown face fill');
    const left=Math.max(0,x-Math.floor(w*pad)), top=Math.max(0,y-Math.floor(h*pad*1.4));
    const dx=Math.min(width,x+w+Math.floor(w*pad))-left, dy=Math.min(height,y+h+Math.floor(h*pad))-top;
    if (Math.min(dx,dy)<5) throw Error('clipped');
    const circle=fill.endsWith('_circle'), soften=fill.startsWith('blur');
    const color=fill.startsWith('white') ? 255 : 0;
    const cx=left+dx/2, cy=top+dy/2, radius=Math.ceil(Math.hypot(dx,dy)/2)+1;
    const x0=circle ? Math.max(0,Math.floor(cx-radius)) : left;
    const y0=circle ? Math.max(0,Math.floor(cy-radius)) : top;
    const x1=circle ? Math.min(width,Math.ceil(cx+radius)+1) : left+dx;
    const y1=circle ? Math.min(height,Math.ceil(cy+radius)+1) : top+dy;
    if (soften) {
        const r=Math.max(4,Math.floor(Math.min(dx,dy)/4)), start=4*(y0*width+x0);
        pass(pixels,tmp,start,y1-y0,x1-x0,4,4*width,r);
        // Only write the circle's span in each column, retaining the full blur kernel.
        pass(tmp,pixels,start,x1-x0,y1-y0,4*width,4,r,circle ? [cx-x0,cy-y0,radius] : null);
        return;
    }
    for (let j=y0;j<y1;j++) for (let i=x0;i<x1;i++) {
        if (circle && (i-cx)**2+(j-cy)**2>radius**2) continue;
        const k=4*(j*width+i);
        pixels[k]=pixels[k+1]=pixels[k+2]=color;
    }
}
