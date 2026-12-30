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
