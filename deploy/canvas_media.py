"""Linux isolated canvas media. Files are addressed relative to pinned directory descriptors."""
import asyncio
from contextlib import contextmanager
from fractions import Fraction
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
import sys
import time
import warnings

from aiohttp import web, BodyPartReader
from PIL import Image, ImageOps

MAX_PIXELS = 4096**2
MAX_FILE = 256 << 20
MAX_REQUEST = MAX_FILE + 16384
FFMPEG = '/usr/bin/ffmpeg'
FFPROBE = '/usr/bin/ffprobe'
IMAGE = {'png':'image/png','jpg':'image/jpeg','jpeg':'image/jpeg','webp':'image/webp','bmp':'image/bmp','gif':'image/gif'}
VIDEO = {'mp4':'video/mp4','mov':'video/quicktime','webm':'video/webm','mkv':'video/x-matroska','avi':'video/x-msvideo'}
AUDIO = {'wav':'audio/wav','flac':'audio/flac','ogg':'audio/ogg','mp3':'audio/mpeg','m4a':'audio/mp4','aac':'audio/aac','opus':'audio/ogg'}
TYPES = IMAGE | VIDEO | AUDIO
INPUT = ['-protocol_whitelist','fd','-format_whitelist','mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,wav,mp3,ogg,flac,aac',
         '-probesize','8388608','-analyzeduration','5000000','-i','fd:']
BUSY = asyncio.Semaphore(2)


def safe(component):
    return bool(re.fullmatch(r'[\w()（） -][\w()（） .,-]{0,189}',component) and component==component.strip(' .'))


def folders(path):
    if not path:
        return []
    parts = path.removesuffix('/').split('/')
    if len(parts)>5 or len(path)>300 or not all(map(safe,parts)):
        raise web.HTTPForbidden()
    return parts


@contextmanager
def directory(root, parts, create=False):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for name in parts:
            if create:
                try:
                    os.mkdir(name,0o700,dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def store(root, parts, file, extension, rate=0):
    file.seek(0,os.SEEK_END)
    if not 0 < file.tell() <= MAX_FILE:
        raise ValueError
    file.seek(0)
    with directory(root, parts, True) as fd:
        name = secrets.token_hex(16)+'.'+extension
        tmp = '.'+name
        handle = os.open(tmp,os.O_CREAT|os.O_EXCL|os.O_WRONLY|os.O_NOFOLLOW,0o600,dir_fd=fd)
        try:
            with os.fdopen(handle,'wb') as dst:
                if rate:
                    while block := file.read(128<<10):
                        time.sleep(len(block)/(rate<<20))
                        dst.write(block)
                else:
                    shutil.copyfileobj(file,dst,128<<10)
            os.link(tmp,name,src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
        finally:
            os.unlink(tmp,dir_fd=fd)
    return dict(name=name,type='input',subfolder='/'.join(parts))


def run(args, src, dst=None):
    src.seek(0)
    result = subprocess.run(args,stdin=src,stdout=dst if dst is not None else subprocess.PIPE,
                            stderr=subprocess.DEVNULL,timeout=180 if dst else 12,check=True,
                            env={'LANG':'C','OPENBLAS_NUM_THREADS':'1'})
    return result.stdout


def probe(src):
    raw = run([FFPROBE,'-v','error','-max_alloc','134217728','-show_entries',
               'stream=codec_type,codec_name,width,height,avg_frame_rate,pix_fmt,channels,sample_rate:format=duration',
               '-of','json',*INPUT], src)
    info = json.loads(raw)
    streams = info['streams']
    duration = float(info['format']['duration'])
    if not 0 < duration <= 900 or not 1 <= len(streams) <= 8:
        raise ValueError
    video = next((s for s in streams if s['codec_type']=='video'),None)
    audio = next((s for s in streams if s['codec_type']=='audio'),None)
    if audio and not (1 <= audio['channels'] <= 8 and 1 <= int(audio['sample_rate']) <= 192000):
        raise ValueError
    if not video:
        if not audio:
            raise ValueError
        return dict(duration=duration)
    width,height = video['width'],video['height']
    fps = float(Fraction(video['avg_frame_rate']))
    if (not 0 < fps <= 120 or not 1 <= max(width,height) <= 4096 or min(width,height)<1
            or width*height > 4096*2160 or fps*duration > 54000):
        raise ValueError
    return dict(duration=duration,fps=fps,size=[width,height],frames=round(duration*fps),
                alpha=video.get('pix_fmt','').startswith(('yuva','rgba','bgra','argb','gbrap')))


def normalize(src, root, parts, extension, route):
    with tempfile.TemporaryFile() as dst:
        if extension in VIDEO or extension in AUDIO:
            meta = probe(src)
            video = 'fps' in meta
            if (video != (extension in VIDEO) or route == 'video' and not video or route == 'audio' and video):
                raise ValueError
            args = ['-map','0:v:0','-map','0:a:0?', '-vf','pad=ceil(iw/2)*2:ceil(ih/2)*2',
                    '-c:v','libx264','-threads','2','-preset','veryfast','-crf','18', '-pix_fmt','yuv420p',
                    '-c:a','aac','-ac','2','-ar','48000','-f','mp4'] if video else [
                    '-map','0:a:0','-c:a','pcm_s16le','-ac','2','-ar','48000','-f','wav']
            run([FFMPEG,'-v','error','-nostdin','-xerror','-max_alloc','134217728','-threads','2',*INPUT,
                 '-map_metadata','-1','-map_chapters','-1','-sn','-dn','-t','900','-fs',str(MAX_FILE),*args,'fd:'],src,dst)
            if dst.seek(0,os.SEEK_END) >= MAX_FILE or probe(dst)['duration'] + .5 < meta['duration']:
                raise ValueError
            return store(root,parts,dst,'mp4' if video else 'wav')
        if route != 'image' or src.tell()>MAX_FILE:
            raise ValueError
        src.seek(0)
        with warnings.catch_warnings():
            warnings.simplefilter('error',Image.DecompressionBombWarning)
            with Image.open(src,formats=['PNG','JPEG','WEBP','BMP','AVIF']) as image:
                if max(image.size)>5760 or image.width*image.height>MAX_PIXELS:
                    raise web.HTTPBadRequest(headers={'X-AM-Image-Error':'dimensions'})
                if getattr(image,'n_frames',1)!=1:
                    raise ValueError
                clean = ImageOps.exif_transpose(image).convert('RGBA')
                clean.info.clear()
                clean.save(dst,format='PNG')
        return store(root,parts,dst,'png')


def check_original(src, extension, route, pixels):
    if extension in VIDEO or extension in AUDIO:
        video = 'fps' in probe(src)
        if video != (extension in VIDEO) or route=='video' and not video or route=='audio' and video:
            raise ValueError
    elif route=='image' and extension in IMAGE:
        src.seek(0)
        with Image.open(src,formats=['PNG','JPEG','WEBP','BMP','GIF']) as image:
            if image.get_format_mimetype()!=IMAGE[extension] or getattr(image,'n_frames',1)!=1:
                raise ValueError
            if max(image.size)>5760 or image.width*image.height>pixels:
                raise web.HTTPBadRequest(headers={'X-AM-Image-Error':'dimensions'})
            image.load()
    else:
        raise ValueError


def original(src, root, parts, extension, route, policy=None):
    policy = policy or {}
    if policy.get('isolate'):
        isolated_check(src,extension,route,policy)
    else:
        check_original(src,extension,route,policy.get('pixels',MAX_PIXELS))
    return store(root,parts,src,extension,policy.get('write',0) if policy.get('isolate') else 0)


def isolated_check(src,extension,route,policy,base=None,output=None):
    # Keep the worker's existing sandbox. No host systemd or user-supplied paths.
    src.seek(0)
    fd = base.fileno() if base else None
    args = [sys.executable,'-I',os.path.abspath(__file__),json.dumps([extension,route,policy,fd,FFPROBE])]
    result = subprocess.run(args,stdin=src,stdout=output or subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                            pass_fds=(fd,) if base else (),timeout=24,env={'LANG':'C','OPENBLAS_NUM_THREADS':'1'})
    if result.returncode==2:
        raise web.HTTPBadRequest(headers={'X-AM-Image-Error':'dimensions'})
    if result.returncode==3:
        raise ValueError
    if result.returncode:
        raise web.HTTPServiceUnavailable()


def mask(src,root,parts,reference,policy=None):
    # Same workspace, native account check and pinned descriptors as /view.
    from multidict import MultiDict
    import folder_paths
    ref=json.loads(reference)
    if not isinstance(ref,dict) or not all(isinstance(v,str) for v in ref.values()):
        raise ValueError
    kind,folders_,name,ext=location(MultiDict(ref))
    if ext not in IMAGE:
        raise ValueError
    roots=dict(input=root,output=folder_paths.get_output_directory(),temp=folder_paths.get_temp_directory())
    src.seek(0)
    policy = policy or {}
    with read_file(roots,kind,folders_,name) as (original_file,_), tempfile.TemporaryFile() as output:
        if policy.get('isolate'):
            isolated_check(src,'png','mask',policy,original_file,output)
        else:
            compose_mask(src,original_file,output,policy.get('pixels',MAX_PIXELS))
        return store(root,parts,output,'png',policy.get('write',0) if policy.get('isolate') else 0)


def compose_mask(src,original_file,output,pixels):
    from PIL.PngImagePlugin import PngInfo
    with Image.open(src,formats=['PNG']) as alpha, \
            Image.open(original_file,formats=['PNG','JPEG','BMP','WEBP','GIF']) as base:
        if (base.size!=alpha.size or max(base.size)>5760 or base.width*base.height>pixels or
                getattr(base,'n_frames',1)!=1 or getattr(alpha,'n_frames',1)!=1):
            raise ValueError
        merged=base.convert('RGBA')
        merged.putalpha(alpha.convert('RGBA').getchannel('A'))
        metadata=PngInfo()
        for key,value in getattr(base,'text',{}).items():
            metadata.add_text(key,value)
        merged.save(output,format='PNG',compress_level=4,pnginfo=metadata)


async def upload(request, directory):
    route = request.path.rsplit('/',1)[-1]
    is_mask=route=='mask' and request.headers.get('X-AM-Original')=='1'
    allowed={'type','subfolder','overwrite'} | ({'original_ref'} if is_mask else set())
    if (route not in ('image','video','audio') and not is_mask or request.method != 'POST'
            or not request.content_length or request.content_type != 'multipart/form-data'
            or 'Content-Encoding' in request.headers):
        raise web.HTTPBadRequest()
    if request.content_length>MAX_REQUEST:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_REQUEST,actual_size=request.content_length)
    if BUSY.locked():
        raise web.HTTPTooManyRequests()
    async with BUSY:
        try:
            fields, extension = {}, None
            policy = None
            if request.headers.get('X-AM-Original')=='1' and 'X-AM-Media-Policy' in request.headers:
                policy = json.loads(request.headers['X-AM-Media-Policy'])
                if not isinstance(policy,dict) or not all(type(policy[k]) is int and lo<=policy[k]<=hi for k,lo,hi in (
                        ('image',1,5<<20),('video',1,15<<20),('pixels',1,34000000),('isolate',0,1),
                        ('cores',1,8),('ram',1,16),('read',1,100),('write',1,100))):
                    raise web.HTTPServiceUnavailable()
                policy['pixels'] = min(MAX_PIXELS,policy['pixels'])
            form = await request.multipart()
            with tempfile.TemporaryFile() as src:
                async for part in form:
                    if (not isinstance(part, BodyPartReader) or 'Content-Encoding' in part.headers
                            or 'Content-Transfer-Encoding' in part.headers):
                        raise ValueError
                    if part.name in ('image','video','audio') and part.filename and extension is None:
                        extension = part.filename.rpartition('.')[2].lower()
                        limit = MAX_FILE
                        if policy:
                            if not is_mask and extension not in TYPES:
                                raise ValueError
                            if is_mask or extension in IMAGE:
                                limit = policy['image']
                            elif extension in VIDEO:
                                limit = policy['video']
                        while block := await part.read_chunk(128<<10):
                            if src.tell()+len(block)>limit:
                                raise web.HTTPRequestEntityTooLarge(max_size=limit,actual_size=src.tell()+len(block))
                            if policy and policy['isolate']:
                                await asyncio.sleep(len(block)/(min(policy['read'],policy['write'])<<20))
                            await asyncio.to_thread(src.write,block)
                    elif part.name in allowed and part.name not in fields and not part.filename:
                        content = await part.read_chunk(4096)
                        if len(content)>1024 or not part.at_eof():
                            raise ValueError
                        fields[part.name] = content.decode()
                    else:
                        raise ValueError
                if not src.tell() or fields.get('type','input') != 'input':
                    raise ValueError
                parts = folders(fields.get('subfolder',''))
                # Original file length before normalization. Consumed only on the private socket.
                size = src.tell()
                save = original if request.headers.get('X-AM-Original')=='1' else normalize
                if is_mask:
                    result=await asyncio.to_thread(mask,src,directory,parts,fields['original_ref'],policy)
                elif policy:
                    result=await asyncio.to_thread(original,src,directory,parts,extension,route,policy)
                else:
                    result = await asyncio.to_thread(save,src,directory,parts,extension,route)
                return web.json_response(result, headers={'X-AM-File-Bytes': str(size)})
        except subprocess.TimeoutExpired:
            raise web.HTTPGatewayTimeout() from None
        except (Image.DecompressionBombError,Image.DecompressionBombWarning):
            raise web.HTTPBadRequest(headers={'X-AM-Image-Error':'dimensions'}) from None
        except (ValueError,TypeError,KeyError,ZeroDivisionError,OverflowError,AssertionError,OSError,SyntaxError,
                subprocess.CalledProcessError):
            raise web.HTTPBadRequest(text='Invalid or oversized media') from None


def interval(header,size):
    if header is None:
        return 0,size-1
    match = re.fullmatch(r'bytes=([0-9]{0,18})-([0-9]{0,18})',header)
    if match and any(match.groups()):
        start = int(match[1]) if match[1] else max(0,size-int(match[2]))
        end = min(size-1,int(match[2])) if match[1] and match[2] else size-1
        if 0<=start<=end:
            return start,end
    raise web.HTTPRequestRangeNotSatisfiable(headers={'Content-Range':f'bytes */{size}'})


def listing(root):
    result = []
    with directory(root,[]) as fd:
        with os.scandir(fd) as entries:
            for item in entries:
                if (safe(item.name) and item.name.rpartition('.')[2].lower() in TYPES
                        and item.is_file(follow_symlinks=False) and item.stat(follow_symlinks=False).st_nlink==1):
                    result.append(item.name)
                    if len(result)>=5000:
                        break
    return sorted(result)


def calculate(source, query):
    if not source.get('fps'):
        return {}
    start,rate,skip,nth,cap = [float(query.get(k,0) or 0) for k in (
        'start_time','force_rate','skip_first_frames','select_every_nth','frame_load_cap')]
    if not all(math.isfinite(v) and 0<=v<=1e6 for v in (start,rate,skip,nth,cap)):
        raise ValueError
    rate = rate or source['fps']
    fps = rate/max(1,nth)
    duration = max(0,source['duration']-start-skip/rate)
    frames = round(duration*fps)
    if cap and frames>cap:
        frames=int(cap)
        duration=frames/fps
    return dict(source=source,loaded=dict(duration=duration,fps=fps,frames=frames))


def location(q):
    kind = q.get('type','output')
    filename = q.get('filename','')
    if kind not in ('input','output','temp') or any(len(q.getall(k,[]))>1 for k in ('filename','type','subfolder')):
        raise web.HTTPForbidden()
    prefix, _, name = filename.rpartition('/')
    if filename.startswith('/') or '//' in filename or not safe(name) or (prefix and q.get('subfolder')):
        raise web.HTTPForbidden()
    folder = prefix or q.get('subfolder','')
    if kind == 'output' and os.environ.get('AM114_NATIVE_ACCOUNTS'):
        if __package__:
            from . import canvas_workspace as workspace
        else:
            import canvas_workspace as workspace
        account_root = workspace.native_media.Account(workspace.current())
        try:
            account_root.authorize_output(folder)
        except PermissionError:
            raise web.HTTPForbidden() from None
        if re.fullmatch(r'tmp[\w-]{8}\.mp4', name):
            # Old widget URLs stay valid after the audited one-time migration.
            from pathlib import Path
            aliases = Path(os.environ['AM114_NATIVE_ACCOUNTS']).with_name('video_aliases.json')
            if aliases.exists():
                mapped = json.loads(aliases.read_bytes()).get(folder+'/'+name)
                if mapped:
                    new_folder, _, name = mapped.rpartition('/')
                    if new_folder.split('/')[:3] != folder.split('/')[:3] or not safe(name):
                        raise web.HTTPForbidden()
                    folder = new_folder
        date, account, task, *rest = folder.split('/')
        parts = [date, account, task, *folders('/'.join(rest))]
    elif kind in ('temp','output') and re.fullmatch(r'[a-f0-9]{32}',folder.partition('/')[0]):
        job, _, rel = folder.partition('/')
        parts = [job, *folders(rel)]
    else:
        parts = folders(folder)
    ext = name.rpartition('.')[2].lower()
    if ext not in TYPES:
        raise web.HTTPForbidden()
    return kind,parts,name,ext


@contextmanager
def read_file(directories,kind,parts,name):
    with directory(directories[kind],parts) as fd:
        handle = os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
    with os.fdopen(handle,'rb') as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
            raise web.HTTPNotFound()
        yield src,info


async def view(request, directories):
    if request.method not in ('GET','HEAD'):
        raise web.HTTPForbidden()
    if request.path == '/internal/files/input':
        return web.json_response(await asyncio.to_thread(listing,directories['input']))
    q = request.query
    kind,parts,name,ext=location(q)
    try:
        with read_file(directories,kind,parts,name) as (src,info):
            if request.path=='/api/vhs/queryvideo':
                if ext not in VIDEO:
                    return web.json_response({})
                if BUSY.locked():
                    raise web.HTTPTooManyRequests()
                async with BUSY:
                    return web.json_response(calculate(await asyncio.to_thread(probe,src),q))
            header = request.headers.get('Range')
            start,end = interval(header,info.st_size)
            out = web.StreamResponse(status=206 if header else 200,headers={
                'Accept-Ranges':'bytes', 'Content-Type':TYPES[ext], 'X-Content-Type-Options':'nosniff',
                'Cache-Control':'private, no-store'})
            # Uploads are immutable and use unique names. Hash the file identity,
            # not the file, so a range probe stays O(1) without leaking inode data.
            if kind == 'input':
                version = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                out.headers['ETag'] = '"' + hashlib.sha256(repr(version).encode()).hexdigest() + '"'
            out.content_length=end-start+1
            if header:
                out.headers['Content-Range']=f'bytes {start}-{end}/{info.st_size}'
            await out.prepare(request)
            if request.method=='GET':
                src.seek(start)
                remaining=out.content_length
                while remaining:
                    block=await asyncio.to_thread(src.read,min(128<<10,remaining))
                    if not block:
                        raise ConnectionResetError
                    await out.write(block)
                    remaining-=len(block)
            await out.write_eof()
            return out
    except (FileNotFoundError,NotADirectoryError,PermissionError):
        raise web.HTTPNotFound() from None
    except (ValueError,TypeError,OverflowError,ZeroDivisionError,KeyError,subprocess.SubprocessError):
        raise web.HTTPBadRequest() from None
    except OSError as exc:
        import errno
        if exc.errno==errno.ELOOP:
            raise web.HTTPNotFound() from None
        raise


if __name__=='__main__':
    import resource
    ext,route,policy,fd,FFPROBE = json.loads(sys.argv[1])
    os.sched_setaffinity(0,sorted(os.sched_getaffinity(0))[:policy['cores']])
    resource.setrlimit(resource.RLIMIT_AS,(policy['ram']<<30,)*2)
    resource.setrlimit(resource.RLIMIT_CPU,(15,16))
    resource.setrlimit(resource.RLIMIT_FSIZE,(MAX_FILE,)*2)
    try:
        if route=='mask':
            with os.fdopen(fd,'rb') as base:
                compose_mask(sys.stdin.buffer,base,sys.stdout.buffer,policy['pixels'])
        else:
            check_original(sys.stdin.buffer,ext,route,policy['pixels'])
    except (web.HTTPBadRequest,Image.DecompressionBombError,Image.DecompressionBombWarning):
        sys.exit(2)
    except (ValueError,TypeError,KeyError,ZeroDivisionError,OverflowError,AssertionError,OSError,SyntaxError,
            subprocess.CalledProcessError):
        sys.exit(3)
