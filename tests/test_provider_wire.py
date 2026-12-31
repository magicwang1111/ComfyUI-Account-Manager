import io
from pathlib import Path
import struct

import pytest
from deploy import provider_wire as wire


def encode(x, **kwargs):
    stream = io.BytesIO()
    wire.dump(x, stream, **kwargs)
    return stream.getvalue()


def test_primitives():
    data = {'task': (True, False, None, -34, 2**64-1, 0.25, ['第一行\n第二行 16:9 text/image', ''])}
    assert wire.load(io.BytesIO(encode(data))) == data


@pytest.mark.parametrize('value', [float('nan'), float('inf'), 2**64, b'bin', object(),
                                   {'api_key': ''}, {'secret': 'placeholder'}, {'x': {'token': 'placeholder'}},
                                   'https://example.invalid/', '/tmp/sample', 'text\n/home/work/result', '文件路径为/tmp/item',
                                   'C:\\test', '../output', 'a/../file', 'Bearer placeholder', 'token=test',
                                   'first\x00last', {'waveform': 'wrong'}])
def test_invalid_value(value):
    with pytest.raises(ValueError):
        encode(value)


def test_bounded(monkeypatch):
    cyclic = []
    cyclic.append(cyclic)
    for x in [cyclic, [None]*(wire.MAX_ITEMS+1), 'a'*(wire.MAX_TEXT+1)]:
        with pytest.raises(ValueError):
            encode(x)
    valid = encode('abcd')
    monkeypatch.setattr(wire, 'MAX_BYTES', len(valid)-1)
    with pytest.raises(ValueError):
        wire.load(io.BytesIO(valid))
    with pytest.raises(ValueError):
        encode('abcd')


@pytest.mark.parametrize('data', [b'', b'X', b'NF', b'L\xff\xff\xff\xff', b'S\0\0\0\5abc',
                                  b'S\0\0\0\4/tmp', b'S\0\0\0\5/a/b/', b'A\4'+b'\xff'*16,
                                  b'D'+struct.pack('>d', float('nan')),
                                  b'M\0\0\0\2'+2*(b'S\0\0\0\1xT'), b'M\0\0\0\1S\0\0\0\6secretN'])
def test_untrusted_input(data):
    with pytest.raises(ValueError):
        wire.load(io.BytesIO(wire.MAGIC+data))


def test_tensors():
    torch = pytest.importorskip('torch')
    image = torch.rand(1, 24, 32, 3).transpose(1, 2)
    mask = torch.rand(1, 32, 24)
    audio = {'waveform': torch.randn(1, 2, 48000), 'sample_rate': 48000}
    i, m, a = wire.load(io.BytesIO(encode((image, mask, audio))))
    assert torch.equal(i, image) and torch.equal(m, mask)
    assert a['sample_rate'] == 48000 and torch.equal(a['waveform'], audio['waveform'])
    for value in [image.double(), image.flatten(), torch.full((2, 2), float('inf')),
                  dict(audio, sample_rate=-1), torch.zeros(1, 8, 8, 2)]:
        with pytest.raises(ValueError):
            encode(value)


def sample(path):
    av = pytest.importorskip('av')
    with av.open(str(path), 'w', format='mp4') as output:
        stream = output.add_stream('mpeg4', rate=24)
        stream.width = stream.height = 32
        frame = av.VideoFrame(32, 32, format='yuv420p')
        for plane in frame.planes:
            plane.update(bytes(plane.buffer_size))
        for packet in stream.encode(frame):
            output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)


def test_video_paths(tmp_path):
    root, scratch = tmp_path/'owned', tmp_path/'scratch'
    root.mkdir()
    scratch.mkdir()
    src = root/'private.mp4'
    sample(src)
    encoded = encode((False, [str(src)]), roots=[root])
    assert b'private.mp4' not in encoded
    with pytest.raises(ValueError):
        wire.load(io.BytesIO(encoded))
    with pytest.raises(ValueError):
        wire.load(io.BytesIO(encoded+b'?'), media_dir=scratch)
    assert not list(scratch.iterdir())
    received = Path(wire.load(io.BytesIO(encoded), media_dir=scratch)[1][0])
    assert received.parent == scratch and received.read_bytes() == src.read_bytes()
    with pytest.raises(ValueError):
        encode(str(src), roots=[scratch])
    with pytest.raises(ValueError):
        encode(str(src))
    src.write_bytes(b'unsupported contents')
    with pytest.raises(ValueError):
        encode(str(src), roots=[root])


def test_disguised_video(tmp_path):
    pytest.importorskip('av')
    fake = b'\0\0\0\x10ftypisom' + bytes(48)
    frame = wire.MAGIC + b'P' + struct.pack('>I', len(fake)) + fake
    with pytest.raises(ValueError):
        wire.load(io.BytesIO(frame), media_dir=tmp_path)
    assert not list(tmp_path.iterdir())


def test_native_video(tmp_path):
    pytest.importorskip('comfy_api')
    media = wire.video_type()
    src = tmp_path/'clip.mp4'
    sample(src)
    for video in [media(str(src)), media(io.BytesIO(src.read_bytes()))]:
        encoded = encode(video, roots=[tmp_path])
        result = wire.load(io.BytesIO(encoded), media_dir=tmp_path)
        assert type(result) is media and result.get_dimensions() == (32, 32)
        assert Path(result.get_stream_source()) != src


def test_prose_is_data_not_configuration():
    prompt = r'Use https://example.org/a and \alpha /beta C:\examples'
    for data in ({'prompt':prompt,'negative_prompt':prompt}, (prompt,)):
        assert wire.load(io.BytesIO(encode(data))) == data
    for data in ({'endpoint':prompt},{'source_url':prompt}):
        with pytest.raises(ValueError):
            encode(data)


def test_input_strings_never_open_files(monkeypatch):
    monkeypatch.setattr(wire,'video_source',lambda *args:pytest.fail('unexpected file access'))
    for value in ('/tmp/movie.mp4','https://example.org/?token=sample','Bearer placeholder','token=test'):
        data={'prompt':value,'custom_label':value}
        assert wire.load(io.BytesIO(encode(data)))==data


def test_five_image_request(tmp_path):
    """Replay the actual dimensions through the sender, without a provider call."""
    from deploy import pool_calls
    import tempfile
    torch = pytest.importorskip('torch')
    name = 'ComfyUI-Seedream 5.5'
    plan = pool_calls.Plan('test', tmp_path, {'3': {'class_type': name}})
    image = torch.full((5, 2562, 1920, 3), 0.1234567)
    image[-1, -1, -1, -1] = 0.9876543
    params = {'image': image, 'prompt': 'synthetic'}
    plan.invoke('test', '3', name, params, roots=(), media_dir=tmp_path)
    assert plan.pending == {'3': name}
    with (plan.files/(pool_calls.key('3')+'.req')).open('rb') as src, tempfile.TemporaryFile() as dst:
        import shutil
        shutil.copyfileobj(src, dst, 1 << 20)
        assert 295142400 < dst.tell() < 295143000
        dst.seek(0)
        result = wire.load(dst, request=True)
    assert result['prompt'] == 'synthetic' and torch.equal(result['image'], image)
    with pytest.raises(ValueError):  # Old Workers must still be able to read every return value.
        encode((image,))


def test_batch_limits_and_diagnostic(tmp_path):
    from deploy import pool_calls
    torch = pytest.importorskip('torch')
    assert wire.tensor_size((5, 2562, 1920, 3)) == 295142400
    for shape in ((1, 6000, 6000, 3), (8, 2562, 1920, 3), (2, 40000000)):
        with pytest.raises(ValueError):
            wire.tensor_size(shape)
    name = 'ComfyUI-Seedream 5.5'
    plan = pool_calls.Plan('test', tmp_path, {'3': {'class_type': name}})
    image = torch.zeros(1).expand(8, 2562, 1920, 3)
    with pytest.raises(RuntimeError, match='384 MiB'):
        plan.invoke('test', '3', name, {'image': image}, roots=(), media_dir=tmp_path)
    assert not plan.pending and not list(plan.files.iterdir())
    data = dict(node_id='3', node_type=name)
    assert plan.project_error(data) == 'tensorlimit'
    from deploy import canvas_114, pool_dispatch
    from monitor import canvas_tracking
    import json
    event = {'status': dict(status_str='error', messages=[['execution_error', data]])}
    receipt = canvas_114.history_status(event)
    evidence = json.loads(pool_dispatch.diagnostics('test', receipt)[8:])
    info = canvas_tracking.failure_fields(evidence)
    assert '450.35' in info['summary'] and '6 张' in info['suggestion']
    evidence['details'].update(count=2, width=5000, height=5000, actual=(600000000+1023)//1024)
    assert canvas_tracking.failure_fields(evidence)['suggestion'] == '请降低图片分辨率。'
    evidence['details']['width'] = 'private'
    assert 'private' not in str(canvas_tracking.failure_fields(evidence))
    assert all(x in data['exception_message'] for x in ['8 张', '1920×2562', '450.35', '未提交'])


def test_private_mapping_and_stream_fallback(monkeypatch, tmp_path):
    import tempfile
    import mmap
    import os
    import sys
    import numpy as np
    torch = pytest.importorskip('torch')
    monkeypatch.setattr(wire, 'MMAP_MIN', 64)
    x = torch.rand(2, 8, 11, 3).transpose(1, 2)
    packed = encode(({'image': x}, 37, x, 'tail'))
    with tempfile.TemporaryFile() as f:
        f.write(packed)
        f.seek(0)
        tracked = []
        original = np.empty
        monkeypatch.setattr(np, 'empty', lambda *a, **kw: tracked.append(a) or original(*a, **kw))
        a, n, b, tail = wire.load(f)
        if sys.platform == 'linux' and os.fstat(f.fileno()).st_nlink == 0:
            assert not tracked
        assert (n, tail) == (37, 'tail') and torch.equal(a['image'], x)
        a['image'].zero_()
        f.seek(0)
        assert f.read() == packed
        f.seek(0)
        monkeypatch.setattr(mmap, 'mmap', lambda *a, **kw: (_ for _ in ()).throw(OSError()))
        assert torch.equal(wire.load(f)[2], x)
        assert tracked
    assert torch.equal(b, x)
    assert torch.equal(wire.load(io.BytesIO(packed))[2], x)


def test_private_mapping_rejects_invalid_data(monkeypatch):
    import tempfile
    torch = pytest.importorskip('torch')
    monkeypatch.setattr(wire, 'MMAP_MIN', 64)
    data = encode(torch.zeros(1025, 1025))
    for invalid in (data[:-1], data+b'?', data[:-4]+struct.pack('<f', float('nan'))):
        with tempfile.TemporaryFile() as f:
            f.write(invalid)
            f.seek(0)
            with pytest.raises(ValueError):
                wire.load(f)
