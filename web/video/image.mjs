const MIN = 256, MAX = 5760;

export const image = file => file instanceof File &&
    (/^image\/(png|jpeg|webp|bmp|avif|gif)$/i.test(file.type) || /\.(png|jpe?g|webp|bmp|avif|gif)$/i.test(file.name));

// The 114 canvas targets total pixels. The classic editor keeps its min-side policy.
export function imageDimensions(w, h, limits) {
    const small = Math.min(w,h), large = Math.max(w,h);
    const pixels = Math.min(limits.pixels ?? MAX*MAX, limits.targetPixels ?? Infinity);
    const scale = Math.min(MAX / large, Math.sqrt(pixels / (w*h)),
        limits.targetPixels ? Infinity : Math.max(1, MIN / small));
    // Reusing an integer-rounded image must not cause another resize or upload.
    if (limits.targetPixels && scale >= 1 && pixels - w*h < w+h) return [w,h];
    let width = Math.max(1, Math.round(w * scale)), height = Math.max(1, Math.round(h * scale));
    if (width * height > pixels) {
        // Keep the nearest short edge if one pixel on the long edge is enough.
        if (limits.targetPixels && width*height - pixels <= Math.min(width,height)) {
            if (width >= height) width--;
            else height--;
        } else {
            width = Math.max(1, Math.floor(w * scale));
            height = Math.max(1, Math.floor(h * scale));
        }
    }
    return [width,height];
}

export async function fitImage(file, maxBytes = 3 * 1024**2, limits = {}) {
    const source = new Image();
    const url = URL.createObjectURL(file);
    try {
        source.src = url;
        await source.decode();
        const w = source.naturalWidth, h = source.naturalHeight;
        if (!w || !h) throw new Error('invalid dimensions');
        const normalize = limits.still && (/image\/(gif|avif)/i.test(file.type) || /\.(gif|avif)$/i.test(file.name));
        let [width,height] = imageDimensions(w,h,limits);
        const minimum = limits.targetPixels ? 1 : MIN;
        if (!normalize && width === w && height === h && Math.min(w,h) >= minimum && file.size <= maxBytes) return file;
        // Never flatten an animated file to its first frame.
        const bytes = new Uint8Array(await file.slice(0, 65536).arrayBuffer());
        const header = new TextDecoder('latin1').decode(bytes);
        if (header.startsWith('GIF') || (header.startsWith('RIFF') && header.includes('ANIM')) ||
            (header.startsWith('\x89PNG') && header.includes('acTL')) || header.includes('ftypavis')) {
            throw new Error('animated image');
        }
        const canvas = document.createElement('canvas');
        const ctx = canvas.getContext('2d');
        const jpeg = file.type === 'image/jpeg' || /\.jpe?g$/i.test(file.name);
        // WebP retains alpha. Keep PNG when the first resize already fits.
        const encode = (type, quality) => new Promise(resolve => canvas.toBlob(resolve, type, quality));
        for (let pass = 0; pass < 8; pass++) {
            canvas.width = Math.max(width, minimum);
            canvas.height = Math.max(height, minimum);
            ctx.imageSmoothingQuality = 'high';
            if (jpeg) {
                ctx.fillStyle = '#ffffff';
                ctx.fillRect(0, 0, canvas.width, canvas.height);
            }
            ctx.drawImage(source, Math.floor((canvas.width-width)/2), Math.floor((canvas.height-height)/2), width, height);
            let blob;
            if (!jpeg && !pass && file.size <= maxBytes) blob = await encode('image/png');
            for (const quality of [.92, .8, .68]) {
                if (blob && blob.size <= maxBytes) break;
                blob = await encode(jpeg ? 'image/jpeg' : 'image/webp', quality);
            }
            if (!blob?.size) throw new Error('图片压缩失败，请转换格式后重试');
            if (blob.size <= maxBytes) {
                canvas.width = canvas.height = 0;
                const ext = blob.type === 'image/webp' ? '.webp' : jpeg ? '.jpg' : '.png';
                const name = file.name.replace(/\.[^.]*$/, '') + ext;
                return new File([blob], name, {type:blob.type});
            }
            if (limits.targetPixels && maxBytes >= limits.image) throw new Error('图片在目标分辨率下仍超过体积上限，请更换素材');
            const factor = Math.min(.85, .94 * Math.sqrt(maxBytes / blob.size));
            width = Math.max(1, Math.round(width * factor));
            height = Math.max(1, Math.round(height * factor));
        }
        throw new Error('图片仍超过体积上限，请降低分辨率后重试');
    } finally {
        URL.revokeObjectURL(url);
    }
}
