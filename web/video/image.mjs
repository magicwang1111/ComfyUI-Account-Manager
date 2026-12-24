const MIN = 256, MAX = 5760;

export const image = file => file instanceof File &&
    (/^image\/(png|jpeg|webp|bmp|avif|gif)$/i.test(file.type) || /\.(png|jpe?g|webp|bmp|avif|gif)$/i.test(file.name));

export async function fitImage(file) {
    const source = new Image();
    const url = URL.createObjectURL(file);
    try {
        source.src = url;
        await source.decode();
        const w = source.naturalWidth, h = source.naturalHeight;
        const small = Math.min(w, h), large = Math.max(w, h);
        if (small >= MIN && large <= MAX) return file;
        if (!small) throw new Error('invalid dimensions');
        // Never flatten an animated file to its first frame.
        const bytes = new Uint8Array(await file.slice(0, 65536).arrayBuffer());
        const header = new TextDecoder('latin1').decode(bytes);
        if (header.startsWith('GIF') || (header.startsWith('RIFF') && header.includes('ANIM')) ||
            (header.startsWith('\x89PNG') && header.includes('acTL')) || header.includes('ftypavis')) {
            throw new Error('animated image');
        }
        const scale = Math.min(MAX / large, Math.max(1, MIN / small));
        const width = Math.max(1, Math.round(w * scale)), height = Math.max(1, Math.round(h * scale));
        const canvas = document.createElement('canvas');
        canvas.width = Math.max(width, MIN);
        canvas.height = Math.max(height, MIN);
        const ctx = canvas.getContext('2d');
        ctx.imageSmoothingQuality = 'high';
        const jpeg = file.type === 'image/jpeg' || /\.jpe?g$/i.test(file.name);
        if (jpeg) {
            ctx.fillStyle = '#ffffff';
            ctx.fillRect(0, 0, canvas.width, canvas.height);
        }
        ctx.drawImage(source, Math.floor((canvas.width-width)/2), Math.floor((canvas.height-height)/2), width, height);
        const blob = await new Promise(resolve => canvas.toBlob(resolve, jpeg ? 'image/jpeg' : 'image/png', .95));
        canvas.width = canvas.height = 0;
        if (!blob) throw new Error('image encode');
        const name = jpeg || /\.png$/i.test(file.name) ? file.name : file.name.replace(/\.[^.]+$/, '') + '.png';
        return new File([blob], name, {type:blob.type});
    } finally {
        URL.revokeObjectURL(url);
    }
}
