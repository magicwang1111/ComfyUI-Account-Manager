"""Bounded, data-only provider RPC. A file contains exactly one complete message.

Pass only the current task's owned media roots. The receiver chooses the private
scratch directory and must dispose of it after consumers finish with video files.
Network destinations and method/argument authorization belong to the dispatcher.
"""
import io
import math
import mmap
import os
from pathlib import Path
import re
import stat
import struct
import sys
import tempfile

MAX_BYTES = 512 << 20
MAX_TENSOR = 256 << 20
# Three concurrent calls per isolated provider. Keep the existing 512 MiB
# aggregate budget, including all images, audio, video and AMW1 headers.
MAX_IMAGE_BATCH = 384 << 20
MMAP_MIN = 16 << 20
MAX_TEXT = 1 << 20
MAX_ITEMS = 8192
MAGIC = b'AMW1'
SECRET = re.compile(r'api[ _-]?key|credential|password|passwd|secret|private[ _-]?key|'
                    r'access[ _-]?key|authorization|cookie|(?:^|[_-])token$|base_url|endpoint', re.I)
# Only operational arguments can be interpreted as locations. A string in
# a normal input must never cause the encoder to open a local file.
LOCATION_FIELD = re.compile(r'(?:^|_)(?:url|uri|path|dir|directory|file|folder|original_mp4)$',re.I)


def ordinary(field):
    return bool(field and not LOCATION_FIELD.search(field) and not SECRET.search(field))


LOCATION = re.compile(r'://|\\|(?:^|[\s"\'=:,(])(?:/(?![ \t])|[a-z]:/|\.\.?/|~/)|'
                      r'/(?:home|root|etc|usr|runtime|core|tmp|opt|srv|var|mnt|proc|dev|run)/|(?:^|/)\.\.(?:/|$)', re.I)
PRIVATE_PATH = re.compile(r'(?:^|[\s=])(?:/(?:home|root|etc|usr|runtime|core|tmp|opt|srv|var|mnt|proc|dev|run)/|\.\./)|^/[^/\s]+/\S+$|=/[^/\s]+/')
UNSAFE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]|-----BEGIN|\bBearer\s+|\bsk-[\w-]{12,}|'
                    r'https?://[^/\s@]+:[^/\s@]+@|'
                    r'\b(?:api[ _-]?key|authorization|access[ _-]?key|password|secret|token|cookie)\s*["\']?\s*[:=]',
                    re.I | re.M)


def require(ok):
    if not ok:
        raise ValueError('Unsupported or malformed provider data')


def text(value, key=False, *, field=None):
    require(type(value) is str)
    if not key and ordinary(field):
        return value
    require(not UNSAFE.search(value) and not PRIVATE_PATH.search(value))
    if key or field is not None:
        require(not LOCATION.search(value))
    if key:
        require(0 < len(value) <= 128 and not SECRET.search(value) and not value.startswith('__'))
    return value


class TensorLimit(ValueError):
    def __init__(self, shape, size, limit):
        super().__init__('Provider tensor exceeds size limit')
        self.details = dict(actual=(size+1023)//1024, limit=limit//1024)
        if len(shape) == 4:
            count, height, width, channels = shape
            self.details.update(count=count, height=height, width=width, channels=channels)


def tensor_size(shape, *, request=True):
    require(2 <= len(shape) <= 4 and all(0 < n <= 64_000_000 for n in shape))
    require(len(shape) != 4 or (shape[-1] in (1, 3, 4) and max(shape[1:3]) <= 16384))
    size = math.prod(shape)*4
    batch = request and len(shape) == 4 and shape[0] > 1 and shape[-1] in (3, 4)
    limit = MAX_IMAGE_BATCH if batch else MAX_TENSOR
    if size > limit:
        raise TensorLimit(shape, size, limit)
    return size


def check_finite(array):
    # Both callers supply contiguous arrays. Bound temporary boolean storage to 1 MiB.
    import numpy as np
    flat = array.reshape(-1)
    for start in range(0, flat.size, 1 << 20):
        require(np.isfinite(flat[start:start+(1 << 20)]).all())


def private_file(file):
    # Only the completed, unlinked TemporaryFile passed as child stdin is
    # eligible. Never map a named continuation or open a path from the wire.
    if sys.platform == 'linux':
        try:
            fd = file.fileno()
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 0 and file.seekable():
                require(info.st_size <= MAX_BYTES)
                return fd, info.st_size
        except (AttributeError, OSError):
            pass
    return None


def mapped_array(file, source, shape, size):
    if source is None or size < MMAP_MIN:
        return None
    import numpy as np
    fd, total = source
    pos = file.tell()
    require(0 <= pos <= total-size)
    delta = pos % mmap.ALLOCATIONGRANULARITY
    try:
        # An in-place plugin edit gets private pages. torch.from_numpy keeps
        # the array and its mmap alive even after the stream has been closed.
        region = mmap.mmap(fd, delta+size, access=mmap.ACCESS_COPY, offset=pos-delta)
    except (OSError, OverflowError, MemoryError):
        return None
    file.seek(pos+size)
    return np.ndarray(shape, dtype='<f4', buffer=region, offset=delta)


def check_audio(value):
    if 'waveform' in value:
        import torch
        wave, rate = value['waveform'], value.get('sample_rate')
        require(type(rate) is int and 8000 <= rate <= 192000 and type(wave) is torch.Tensor)
        require(wave.ndim == 3 and wave.shape[0] <= 32 and wave.shape[1] <= 8)


def video_type():
    from comfy_api.latest._input_impl.video_types import VideoFromFile
    return VideoFromFile


def video_header(header):
    require(len(header) >= 12)
    if header[4:8] == b'ftyp' and 8 <= int.from_bytes(header[:4], 'big') <= 4096:
        return '.mp4'
    require(header.startswith(b'\x1aE\xdf\xa3') and b'webm' in header)
    return '.webm'


def validate_video(stream, suffix, metadata=None):
    # Force a single demuxer on a file object. No playlists or external references.
    import av
    try:
        stream.seek(0)
        with av.open(stream, mode='r', format='mov' if suffix == '.mp4' else 'matroska',
                     options={'protocol_whitelist': 'none', 'enable_drefs': '0', 'use_absolute_path': '0'}) as container:
            require(len(container.streams.video) == 1 and len(container.streams) <= 8)
            track = container.streams.video[0]
            require(0 < track.width <= 8192 and 0 < track.height <= 8192)
            require(track.width * track.height <= 36_000_000)
            if metadata is not None:
                metadata['audio'] = bool(container.streams.audio)
            if container.duration is not None:
                return container.duration / av.time_base
            if track.frames and track.average_rate:
                return float(track.frames / track.average_rate)
    except (ValueError, OSError, OverflowError, av.error.FFmpegError):
        raise ValueError('Invalid video container') from None


def video_source(value, roots):
    if type(value) is io.BytesIO:
        return value
    require(type(value) is str and Path(value).is_absolute())
    path = Path(value)
    require(path.suffix.lower() in ('.mp4', '.webm', '.mov') and '..' not in path.parts)
    require(any(path.is_relative_to(root) and path != root for root in roots))
    require(path.resolve(strict=True) == path and not path.is_symlink())
    before = path.stat()
    require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1)
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0))
    stream = os.fdopen(fd, 'rb')
    if not os.path.samestat(before, os.fstat(fd)):
        stream.close()
        raise ValueError('Media changed')
    return stream


class Budget:
    def __init__(self):
        self.remaining = MAX_BYTES
        self.items = MAX_ITEMS

    def spend(self, size):
        require(0 <= size <= self.remaining)
        self.remaining -= size

    def visit(self, depth):
        require(self.items and depth <= 16)
        self.items -= 1


def dump(value, file, *, roots=(), durations=None, request=False):
    budget = Budget()
    roots = tuple(Path(root).resolve(strict=True) for root in roots)
    require(all(root.is_dir() and root.parent != root for root in roots))

    def write(data):
        budget.spend(len(data))
        require(file.write(data) == len(data))

    def send_video(source, tag, metadata=None):
        try:
            stream = video_source(source, roots)
        except OSError:
            raise ValueError('Invalid media path') from None
        pos = stream.tell()
        try:
            size = stream.seek(0, 2)
            require(size <= budget.remaining - 5)
            stream.seek(0)
            duration = validate_video(stream, video_header(stream.read(64)), metadata)
            stream.seek(0)
            write(tag + struct.pack('>I', size))
            while size:
                block = stream.read(min(1 << 20, size))
                require(block)
                write(block)
                size -= len(block)
            return duration
        finally:
            if stream is source:
                stream.seek(pos)
            else:
                stream.close()

    def send(x, depth=0, field=''):
        budget.visit(depth)
        if x is None:
            write(b'N')
        elif type(x) is bool:
            write(b'T' if x else b'F')
        elif type(x) is int:
            require(-(1 << 63) <= x < (1 << 64))
            write(b'U'+struct.pack('>Q', x) if x >= 0 else b'I'+struct.pack('>q', x))
        elif type(x) is float:
            require(math.isfinite(x))
            write(b'D'+struct.pack('>d', x))
        elif type(x) is str:
            if not ordinary(field) and len(x) <= 4096 and Path(x).is_absolute():
                send_video(x, b'P')
                return
            require(len(x) <= MAX_TEXT)
            data = text(x, field=field).encode('utf8')
            require(len(data) <= MAX_TEXT)
            write(b'S'+struct.pack('>I', len(data)))
            write(data)
        elif type(x) in (list, tuple, dict):
            require(len(x) <= budget.items)
            write({list:b'L', tuple:b'R', dict:b'M'}[type(x)] + struct.pack('>I', len(x)))
            if type(x) is dict:
                check_audio(x)
                for key, val in x.items():
                    send(text(key, True), depth+1)
                    send(val, depth+1, key)
            else:
                for val in x:
                    send(val, depth+1, None if type(x) is tuple else field)
        elif type(x).__name__ == 'VideoFromFile' and type(x) is video_type():
            # Accessing computed trim/crop can open a path before ownership checks.
            require(x._VideoFromFile__start_time == 0 and x._VideoFromFile__duration == 0
                    and x._VideoFromFile__crop is None)
            metadata = {}
            duration = send_video(x.get_stream_source(), b'V', metadata)
            if durations is not None:
                durations[id(x)] = duration
                durations['audio', id(x)] = metadata['audio']
        else:
            require(type(x).__name__ == 'Tensor')
            import torch
            require(type(x) is torch.Tensor and x.layout == torch.strided and x.dtype == torch.float32)
            size = tensor_size(x.shape, request=request)
            require(size <= budget.remaining)
            array = x.detach().cpu().contiguous().numpy()
            check_finite(array)
            write(b'A'+bytes([x.ndim])+struct.pack('>'+x.ndim*'I', *x.shape))
            write(memoryview(array.astype('<f4', copy=False)).cast('B'))

    write(MAGIC)
    send(value)


def load(file, *, media_dir=None, request=None):
    source = private_file(file)
    # Legacy provider launchers pass the completed temporary file as stdin.
    if request is None:
        request = source is not None or file is getattr(sys.stdin, 'buffer', None)
    budget = Budget()
    created = []

    def read(size):
        budget.spend(size)
        data = file.read(size)
        require(len(data) == size)
        return data

    def length():
        return int.from_bytes(read(4), 'big')

    def receive(depth=0, field=''):
        budget.visit(depth)
        tag = read(1)
        if tag in (b'N', b'T', b'F'):
            return {b'N': None, b'T': True, b'F': False}[tag]
        if tag in (b'U', b'I', b'D'):
            number = struct.unpack({b'U':'>Q', b'I':'>q', b'D':'>d'}[tag], read(8))[0]
            require(math.isfinite(number))
            return number
        if tag == b'S':
            count = length()
            require(count <= MAX_TEXT)
            return text(read(count).decode('utf8'), field=field)
        if tag in (b'M', b'L', b'R'):
            count = length()
            require(count <= budget.items)
            if tag == b'M':
                result = {}
                for _ in range(count):
                    key = text(receive(depth+1), True)
                    require(key not in result)
                    result[key] = receive(depth+1, key)
                check_audio(result)
                return result
            values = [receive(depth+1, None if tag == b'R' else field) for _ in range(count)]
            return tuple(values) if tag == b'R' else values
        if tag == b'A':
            rank = read(1)[0]
            require(2 <= rank <= 4 and sys.byteorder == 'little')
            shape = tuple(length() for _ in range(rank))
            size = tensor_size(shape, request=request)
            require(size <= budget.remaining)
            import numpy as np
            import torch
            array = mapped_array(file, source, shape, size)
            if array is None:
                array = np.empty(shape, dtype='<f4')
                raw = memoryview(array).cast('B')
                for i in range(0, size, 1 << 20):
                    raw[i:i+(1 << 20)] = read(min(size-i, 1 << 20))
            else:
                budget.spend(size)
            check_finite(array)
            return torch.from_numpy(array)
        require(tag in (b'P', b'V') and media_dir is not None)
        size = length()
        require(12 <= size <= budget.remaining)
        header = read(min(64, size))
        suffix = video_header(header)
        directory = Path(media_dir).resolve(strict=True)
        require(directory.is_dir() and directory.parent != directory)
        with tempfile.NamedTemporaryFile(dir=directory, suffix=suffix, delete=False) as stream:
            created.append(stream.name)
            stream.write(header)
            size -= len(header)
            while size:
                chunk = read(min(size, 1 << 20))
                stream.write(chunk)
                size -= len(chunk)
            stream.flush()
            validate_video(stream, suffix)
        return video_type()(stream.name) if tag == b'V' else stream.name

    try:
        require(read(len(MAGIC)) == MAGIC)
        result = receive()
        require(file.read(1) == b'')
        return result
    except BaseException:
        for path in created:
            Path(path).unlink(missing_ok=True)
        raise
