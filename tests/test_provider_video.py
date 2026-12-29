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
    with pytest.raises(ValueError):
        video.approved_hosts()
    monkeypatch.setenv('AM114_VIDEO_HOSTS', 'cdn.example.org')
    approved = video.approved_hosts()
    assert video.result_host('https://cdn.example.org/v.mp4?sig=test', approved) == 'cdn.example.org'
    for url in ['http://cdn.example.org/file', 'https://sub.cdn.example.org/v', 'https://user@cdn.example.org/v',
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
    with pytest.raises(ValueError):
        methods.invoke(registry, name, {'prompt': 'test'}, tmp_path)
    assert not calls
    async def offline(url, root, hosts):
        assert video.result_host(url, hosts) == 'cdn.example.org'
        return str(root/'result.mp4')
    monkeypatch.setattr(video, 'download_result', offline)
    monkeypatch.setenv('AM114_VIDEO_HOSTS', 'cdn.example.org')
    result = methods.invoke(registry, name, {'prompt': 'test'}, tmp_path)
    assert calls == ['test']
    assert result[0] == str(tmp_path/'result.mp4') and len(result) == len(layout)
    assert all(v in ('', '{}') for v in result[1:])


def test_happywan_accelerator_is_specific_to_configured_bailian(monkeypatch):
    known = 'dashscope-result-bj.oss-cn-beijing.aliyuncs.com'
    accelerate = 'dashscope-a717.oss-accelerate.aliyuncs.com'
    target = 'https://'+accelerate+'/video.mp4?sig=synthetic'
    name = 'HappyWan Preview Reference To Video'
    monkeypatch.setenv('AM114_VIDEO_HOSTS', known)
    assert video.result_host(target, video.approved_hosts(name)) == accelerate
    assert video.result_host(target, video.approved_hosts(video.WAN)) == accelerate
    for other in [None, video.SEED+'First-Frame-to-Video', video.KLING+'Kling 4.5 Image2Video']:
        with pytest.raises(ValueError):
            video.result_host(target, video.approved_hosts(other))
    for bad in [target.replace('a717','other'), target.replace('.com/', '.com.example.org/'),
                target.replace('https:', 'http:')]:
        with pytest.raises(ValueError):
            video.result_host(bad, video.approved_hosts(name))
    monkeypatch.setenv('AM114_VIDEO_HOSTS', 'cdn.example.org')
    assert accelerate not in video.approved_hosts(name)


@pytest.mark.parametrize('name,base,host', [
    (video.SEED+'2.5 Omni-to-Video', 'ark-content-generation-cn-beijing.tos-cn-beijing.volces.com',
     'ark-acg-cn-beijing.tos-cn-beijing.volces.com'),
    *((video.KLING+'Kling 4.5 '+mode, 'v1-kling.klingai.com', 'v4-fdl.kechuangai.com')
      for mode in ('Image2Video', 'Reference2Video', 'Text2Video')),
])
def test_authenticated_result_aliases_have_exact_node_and_origin_scope(monkeypatch,name,base,host):
    monkeypatch.setenv('AM114_VIDEO_HOSTS',base)
    url='https://'+host+'/synthetic.mp4'
    assert video.result_host(url,video.approved_hosts(name))==host
    scope = {name} if name.startswith(video.SEED) else {video.KLING+'Kling 4.5 '+mode for mode in ('Image2Video', 'Reference2Video', 'Text2Video')}
    for node in video.VIDEO_NAMES-scope:
        assert host not in video.approved_hosts(node)
    for other in (url.replace('https:', 'http:'),url.replace(host,host+'.example.com'),
                  url.replace(host,'alt.'+host),url.replace(host,host+':444')):
        with pytest.raises(ValueError):
            video.result_host(other,video.approved_hosts(name))
    monkeypatch.setenv('AM114_VIDEO_HOSTS','cdn.example.org')
    assert host not in video.approved_hosts(name)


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
    monkeypatch.setitem(sys.modules, 'folder_paths', SimpleNamespace(get_output_directory=lambda: tmp_path))
    monkeypatch.setitem(sys.modules, 'comfy_execution.utils', SimpleNamespace(get_executing_context=lambda: None))
    refs = SimpleNamespace(resolve={'merged': tmp_path/'inside'/'joined.mp4'}.__getitem__)
    monkeypatch.setattr(jobs, 'claim', lambda *_: refs)
    monkeypatch.setattr(worker, 'concatenate', lambda r, a, b: {(id(refs), 'a', 'b'): ('video', 'merged')}[id(r), a, b])
    result = registry[name]().call_provider(video_1='a', video_2='b', filename_prefix='unused')
    assert result['result'] == ('video', 'merged')
    assert result['ui']['video_url'] == ['/api/view?type=output&subfolder=inside&filename=joined.mp4']
    assert registry[name].OUTPUT_NODE
