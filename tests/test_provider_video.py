import asyncio
from pathlib import Path
import socket

import pytest

from deploy import provider_video as video
from test_provider_wire import sample


class Response:
    status = 200
    content_type = 'video/mp4'
    headers = {}

    def __init__(self, data):
        self.data = data
        self.content = self
        self.content_length = len(data)

    async def iter_chunked(self, limit):
        yield self.data[:12]
        yield self.data[12:]


@pytest.mark.asyncio
async def test_result_and_reference(tmp_path, monkeypatch):
    src = tmp_path/'clip.mp4'
    sample(src)
    folder = tmp_path/'job'
    folder.mkdir()
    result = await video.store(Response(src.read_bytes()), folder)
    assert Path(result).parent == folder
    refs = video.VideoRefs(folder)
    code = refs.register(result)
    assert refs.resolve(code).read_bytes() == src.read_bytes()
    with pytest.raises(ValueError):
        refs.register(src)
    with pytest.raises(ValueError):
        video.VideoRefs(folder).resolve(code)
    with pytest.raises(ValueError):
        refs.resolve(result)
    with monkeypatch.context() as patch:
        patch.setattr(video, 'time', type('Clock', (), {'monotonic': lambda: float('inf')}))
        with pytest.raises(ValueError):
            refs.resolve(code)
    refs.clear()
    with pytest.raises(ValueError):
        refs.resolve(code)


@pytest.mark.asyncio
async def test_invalid_media(tmp_path, monkeypatch):
    response = Response(b'invalid media data')
    for field, value in [('status', 302), ('content_type', 'text/html'), ('content_length', 0),
                         ('headers', {'Content-Encoding': 'gzip'}), ('content_length', video.MAX_VIDEO+1),
                         ('content_length', None)]:
        with monkeypatch.context() as patch:
            patch.setattr(response, field, value)
            with pytest.raises(ValueError):
                await video.store(response, tmp_path)
    assert not list(tmp_path.iterdir())


def test_result_policy(monkeypatch):
    monkeypatch.delenv('AM114_VIDEO_HOSTS', raising=False)
    assert video.approved_hosts() is None
    monkeypatch.setenv('AM114_VIDEO_HOSTS', 'cdn.example.org')
    approved = video.approved_hosts()
    assert video.result_host('https://cdn.example.org/v.mp4?sig=test', approved) == 'cdn.example.org'
    for url in ['http://cdn.example.org/file', 'https://10.0.0.1/v', 'https://localhost/v', 'https://user@cdn.example.org/v',
                'https://cdn.example.org:8443/v', 'https://cdn.example.org/v#text', 'file:///tmp/a',
                'https://cdn.example.org\\bad/v', 'https://127.0.0.1/v']:
        with pytest.raises(ValueError):
            video.result_host(url, approved)


@pytest.mark.asyncio
async def test_resolver_offline(monkeypatch):
    resolver = video.PublicResolver('cdn.example.org')
    async def simulated(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443))]
    monkeypatch.setattr(asyncio.get_running_loop(), 'getaddrinfo', simulated)
    for address in ['127.0.0.1', '10.0.0.1', '169.254.0.1', '192.168.0.1', '224.0.0.1', '::1']:
        with pytest.raises(ValueError):
            await resolver.resolve('cdn.example.org', 443)
    address = '8.8.8.8'
    assert (await resolver.resolve('cdn.example.org', 443))[0]['host'] == address


@pytest.mark.parametrize('name', sorted(video.VIDEO_NAMES))
def test_video_methods(name, tmp_path, monkeypatch):
    from deploy import provider_methods as methods
    from deploy.business_nodes import PROVIDERS
    impl, fields, layout = video.VIDEO_METHODS[name]
    assert name in PROVIDERS and len(fields.split())==len(set(fields.split()))
    calls = []
    def generate(self, prompt):
        calls.append(prompt)
        return {'ui': {'debug': 'no'}, 'result': ('https://cdn.example.org/result', *(['internal']*(len(layout)-1)))}
    cls = type(impl, (), dict(FUNCTION='generate', INPUT_TYPES=staticmethod(lambda: {'required': {'prompt': ('STRING',)}}),
                              generate=generate))
    registry = {name: cls}
    monkeypatch.delenv('AM114_VIDEO_HOSTS', raising=False)
    async def offline(url, root, hosts):
        assert video.result_host(url, hosts) == 'cdn.example.org'
        return str(root/'result.mp4')
    monkeypatch.setattr(video, 'download_result', offline)
    result = methods.invoke(registry, name, {'prompt': 'test'}, tmp_path)
    assert calls == ['test']
    assert result[0] == str(tmp_path/'result.mp4') and len(result) == len(layout)
    assert all(v in ('', '{}') for v in result[1:])


@pytest.mark.parametrize('name', sorted(video.VIDEO_NAMES))
def test_result_cdn_is_not_a_fixed_list(monkeypatch, name):
    monkeypatch.setenv('AM114_VIDEO_HOSTS', 'legacy.example.org')
    for host in ('v2-fdl.kechuangai.com', 'v4-fdl.kechuangai.com', 'new.cdn.example.org',
                 'dashscope-a717.oss-accelerate.aliyuncs.com', 'xn--fsq.xn--fiqs8s'):
        assert video.result_host('https://'+host+'/v.mp4?sig=test',video.approved_hosts(name)) == host


def test_kling45_reference_route_and_ports(monkeypatch):
    from deploy import provider_client
    name = video.KLING + 'Kling 4.5 Reference2Video'
    cls, fields, outputs = video.VIDEO_METHODS[name]
    assert cls == 'Kling45Reference2Video' and outputs == 'V----X'
    assert set(fields.split()) == {'prompt', 'resolution', 'duration', 'prompt_mode', 'aspect_ratio',
                                    'watermark', *(f'image_{i}' for i in range(1, 10))}
    monkeypatch.setenv('AM114_PROVIDERS', 'kling')
    assert provider_client.route(name) == 'kling' and name in provider_client.enabled()
    monkeypatch.setenv('AM114_PROVIDERS', 'wan')
    assert name not in provider_client.enabled()


@pytest.mark.parametrize('name', ['ComfyUI-LLM Timestamp Concat', 'ComfyUI-LLM Concat Video Files'])
def test_both_mergers_use_job_references_and_preview(monkeypatch, tmp_path, name):
    import sys
    from types import SimpleNamespace
    from deploy import provider_worker as worker

    class Node:
        RETURN_TYPES = ('VIDEO', 'STRING')
        OUTPUT_NODE = True

        @staticmethod
        def INPUT_TYPES():
            return {'required': dict.fromkeys(('video_1', 'video_2', 'filename_prefix'), ('STRING',))}

    registry = dict.fromkeys(worker.MERGERS, Node)
    jobs = worker.install(registry, {worker.CONCAT})
    from test_provider_worker import save_path
    monkeypatch.setitem(sys.modules, 'folder_paths', SimpleNamespace(get_output_directory=lambda: tmp_path, get_save_image_path=save_path))
    monkeypatch.setitem(sys.modules, 'comfy_execution.utils', SimpleNamespace(get_executing_context=lambda: None))
    (tmp_path/'inside').mkdir()
    (tmp_path/'inside'/'joined.mp4').write_bytes(b'joined')
    refs = SimpleNamespace(published=set(),resolve={'merged': tmp_path/'inside'/'joined.mp4'}.__getitem__)
    monkeypatch.setattr(jobs, 'claim', lambda *_: (refs, '1'))
    monkeypatch.setattr(worker, 'concatenate', lambda r, a, b: {(id(refs), 'a', 'b'): ('video', 'merged')}[id(r), a, b])
    result = registry[name]().call_provider(video_1='a', video_2='b', filename_prefix='unused')
    assert result['result'] == ('video', 'merged')
    f = result['ui']['video'][0]
    assert (tmp_path/f['subfolder']/f['filename']).read_bytes()==b'joined'
    assert result['ui']['video_url'][0].endswith('filename='+f['filename'])
    if name != worker.CONCAT: assert f['filename']=='unused_00001_.mp4'
    assert registry[name].OUTPUT_NODE
