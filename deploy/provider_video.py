"""Single-task video handles and bounded downloads of trusted generation results.

Only call download_result for a value returned by an approved provider method.
Never forward client-supplied URLs, redirects, request headers or credentials.
"""
import asyncio
import ipaddress
import os
from pathlib import Path
import re
import secrets
import socket
import tempfile
import time
from urllib.parse import urlsplit

if __package__:
    from .provider_wire import require, validate_video, video_header, video_source
else:
    from provider_wire import require, validate_video, video_header, video_source


MAX_VIDEO = 256 << 20
HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
WAN = 'Wan 3.0 API Reference To Video'
SEED = 'ComfyUI-Seedance '
KLING = 'Comfyui-Kling-Wrapper '
COMMON = ('model prompt negative_prompt cfg_scale mode duration camera_control_type camera_control_config '
          'camera_control_value sound voice_preset shot_type image_list')
FRAMES = 'model prompt resolution duration ratio generate_audio watermark'
REFS = ' '.join(f'{media}_{i}' for media, total in [('image', 9), ('video', 3), ('audio', 3)]
                for i in range(1, total+1))
WAN_REFS = ' '.join(f'reference_{media}_{i}' for media in ['audio','video'] for i in range(1, 6))
# First result is a verified task-local path. No vendor URLs, IDs or JSON leave the service.
VIDEO_METHODS = {
    SEED+'2.5 Omni-to-Video': ('Seedance25OmniNode', FRAMES+' omni_reference_task_type', 'V--'),
    WAN: ('WanReferenceToVideo', 'model_version prompt resolution aspect_ratio duration negative_prompt '
          'enhance_prompt seed super_resolution audio_generation reference_images '+WAN_REFS, 'V--'),
    'HappyWan Preview Reference To Video': ('HappyWanReferenceToVideo',
          'prompt reference_task_type resolution ratio duration audio return_last_frame model', 'V--'),
    SEED+'First-Frame-to-Video': ('SeedanceFirstFrameNode', FRAMES+' image reference_video reference_audio', 'V--'),
    SEED+'Multimodal-to-Video': ('SeedanceMultimodalNode', FRAMES+' '+REFS, 'V--'),
    KLING+'Image2Video': ('Image2VideoNode', COMMON+' image image_tail', 'V-'),
    KLING+'Text2Video': ('Text2VideoNode', COMMON+' aspect_ratio', 'V-'),
    KLING+'Kling 4.5 Image2Video': ('Kling45Image2Video',
          'prompt resolution duration prompt_mode first_frame last_frame watermark', 'V----X'),
    KLING+'Kling 4.5 Reference2Video': ('Kling45Reference2Video',
          'prompt resolution duration prompt_mode aspect_ratio watermark ' +
          ' '.join(f'image_{i}' for i in range(1, 10)), 'V----X'),
    KLING+'Kling 4.5 Text2Video': ('Kling45Text2Video',
          'prompt resolution duration prompt_mode aspect_ratio watermark', 'V----X'),
}
VIDEO_NAMES = frozenset(VIDEO_METHODS)


class VideoRefs:
    """Create a fresh instance for each job. Never reuse handles across jobs."""
    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        require(self.root.is_dir() and self.root.parent != self.root)
        self.entries = {}

    def register(self, path):
        require(len(self.entries) < 128)
        with video_source(str(path), (self.root,)) as stream:
            require(os.fstat(stream.fileno()).st_size <= MAX_VIDEO)
            validate_video(stream, video_header(stream.read(64)))
            info = os.fstat(stream.fileno())
        ref = 'am114-video-'+secrets.token_hex(32)
        self.entries[ref] = (time.monotonic()+10800, Path(path), info)
        return ref

    def resolve(self, ref):
        require(type(ref) is str and ref in self.entries)
        deadline, path, info = self.entries[ref]
        require(time.monotonic() < deadline)
        with video_source(str(path), (self.root,)) as stream:
            checked = os.fstat(stream.fileno())
            require(os.path.samestat(info, checked) and info.st_size == checked.st_size
                    and info.st_mtime_ns == checked.st_mtime_ns)
        return path

    def clear(self):
        self.entries.clear()


def approved_hosts(name=None):
    hosts = frozenset(x.strip().lower() for x in os.getenv('AM114_VIDEO_HOSTS', '').split(',') if x.strip())
    require(hosts and len(hosts) <= 64 and all(len(h) <= 253 and HOST.fullmatch(h) for h in hosts))
    # Exact result hosts returned by the corresponding authenticated task APIs.
    # Keep private overrides and unrelated providers independent of these aliases.
    if name in (WAN, 'HappyWan Preview Reference To Video') and 'dashscope-result-bj.oss-cn-beijing.aliyuncs.com' in hosts:
        return hosts | {'dashscope-a717.oss-accelerate.aliyuncs.com'}
    if name == SEED+'2.5 Omni-to-Video' and 'ark-content-generation-cn-beijing.tos-cn-beijing.volces.com' in hosts:
        return hosts | {'ark-acg-cn-beijing.tos-cn-beijing.volces.com'}
    if name in {KLING+'Kling 4.5 '+mode for mode in ('Image2Video', 'Reference2Video', 'Text2Video')} and 'v1-kling.klingai.com' in hosts:
        return hosts | {'v4-fdl.kechuangai.com'}
    return hosts


def result_host(url, hosts):
    require(type(url) is str and 1 <= len(url) <= 16384 and url.isascii())
    require(not re.search(r'[\x00-\x20\x7f\\#]', url))
    parsed = urlsplit(url)
    require(parsed.scheme == 'https' and parsed.hostname in hosts and parsed.path.startswith('/'))
    require(parsed.netloc.lower() in (parsed.hostname, parsed.hostname+':443'))
    return parsed.hostname


class PublicResolver:
    """Resolve once and give the verified addresses directly to the HTTPS connector."""
    def __init__(self, approved):
        self.approved = approved

    async def resolve(self, host, port=0, family=socket.AF_INET):
        require(host == self.approved and port == 443)
        records = await asyncio.get_running_loop().getaddrinfo(host, 443, family=socket.AF_INET,
                                                                type=socket.SOCK_STREAM)
        result = []
        for af, _, proto, _, addr in records:
            ip = ipaddress.ip_address(addr[0])
            require(ip.version == 4 and ip.is_global and not ip.is_multicast and not ip.is_reserved)
            result.append(dict(hostname=host, host=str(ip), port=443, family=af, proto=proto,
                               flags=socket.AI_NUMERICHOST))
        require(result)
        return result

    async def close(self):
        pass


async def store(response, root):
    require(response.status == 200 and response.headers.get('Content-Encoding', 'identity') == 'identity')
    require(response.content_type in ('video/mp4', 'application/octet-stream'))
    require(response.content_length is None or 12 <= response.content_length <= MAX_VIDEO)
    with tempfile.NamedTemporaryFile(dir=root, suffix='.mp4', delete=False) as stream:
        try:
            size = 0
            async for chunk in response.content.iter_chunked(1 << 20):
                size += len(chunk)
                require(size <= MAX_VIDEO)
                stream.write(chunk)
            require(response.content_length in (None, size))
            stream.seek(0)
            require(video_header(stream.read(64)) == '.mp4')
            validate_video(stream, '.mp4')
            return stream.name
        except BaseException:
            stream.close()
            Path(stream.name).unlink(missing_ok=True)
            raise


async def download_result(url, root, hosts):
    from aiohttp import ClientSession, ClientTimeout, DummyCookieJar, TCPConnector
    from yarl import URL
    import ssl
    import certifi
    host = result_host(url, hosts)
    target = URL(url, encoded=True)
    require(target.raw_host == host and target.port == 443)
    connector = TCPConnector(resolver=PublicResolver(host), family=socket.AF_INET, use_dns_cache=False,
                             ssl=ssl.create_default_context(cafile=certifi.where()))
    timeout = ClientTimeout(total=180, connect=10, sock_read=30)
    async with ClientSession(connector=connector, trust_env=False, timeout=timeout, auto_decompress=False,
                             cookie_jar=DummyCookieJar(), headers={'Accept-Encoding': 'identity'}) as client:
        async with client.get(target, allow_redirects=False) as response:
            return await store(response, root)
