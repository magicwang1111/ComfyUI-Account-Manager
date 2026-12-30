from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from deploy import provider_worker as worker
from test_provider_wire import sample

GEN = 'Wan 3.0 API Reference To Video'
SHOW = 'Wan 3.0 API Preview Video'


class Original:
    FUNCTION = 'generate'
    RETURN_TYPES = ('STRING', 'STRING', 'STRING')
    RELATIVE_PYTHON_MODULE = 'custom_nodes.provider'
    CATEGORY = 'Vendor'

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {'prompt': ('STRING',)}, 'optional': {'reference_link_url': ('STRING',)},
                'hidden': {'dynprompt': 'DYNPROMPT', 'unique_id': 'UNIQUE_ID'}}

    def generate(self, *args, **kwargs):
        raise AssertionError

    def check_lazy_status(self):
        raise AssertionError


class Preview(Original):
    RETURN_TYPES = ('STRING',)
    OUTPUT_NODE = True

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {'video_url': ('STRING',)}}


def save_path(prefix, root):
    path = Path(root)/prefix
    path.parent.mkdir(exist_ok=True, parents=True)
    return str(path.parent), path.name, 1, prefix.rpartition('/')[0], prefix


@pytest.fixture
def setup(tmp_path, monkeypatch):
    context = SimpleNamespace(prompt_id='job', node_id='1', list_index=0)
    calls = []
    def invoke(prompt, node, name, params, *, roots, media_dir):
        calls.append((prompt, node, name, params))
        assert media_dir in roots
        target = media_dir/f'demo-{len(calls)}.mp4'
        sample(target)
        return str(target), '', ''
    monkeypatch.setitem(sys.modules, 'provider_client', SimpleNamespace(invoke=invoke))
    monkeypatch.setitem(sys.modules, 'folder_paths', SimpleNamespace(get_output_directory=lambda: tmp_path, get_save_image_path=save_path,
        get_input_directory=lambda: tmp_path/'in', get_temp_directory=lambda: tmp_path/'tmp'))
    monkeypatch.setitem(sys.modules, 'comfy_execution.utils', SimpleNamespace(get_executing_context=lambda: context))
    registry = {GEN: Original, SHOW: Preview, 'unsupported': Original}
    worker.install(registry, frozenset({GEN, SHOW}))
    return registry, context, calls


def test_adapter_and_preview(setup, tmp_path):
    registry, context, calls = setup
    node = registry[GEN]()
    assert node.CATEGORY == Original.CATEGORY and node.INPUT_TYPES()['required'] == Original.INPUT_TYPES()['required']
    assert registry['unsupported'] is Original and not hasattr(node, 'check_lazy_status')
    assert not hasattr(node, 'generate')
    result = getattr(node, node.FUNCTION)(prompt='test', reference_link_url='', unique_id='x', dynprompt=object())
    assert calls == [('job', '1', GEN, {'prompt': 'test'})]
    ref = result[0]
    assert ref.startswith('am114-video-') and str(tmp_path) not in ref
    node.call_provider(prompt='test')
    context.list_index = 1
    node.call_provider(prompt='test')
    assert len({row[1] for row in calls}) == 3
    context.node_id = '2'
    context.list_index = None
    preview = registry[SHOW]()
    assert preview.OUTPUT_NODE
    rendered = preview.call_provider(video_url=ref)
    link = urlsplit(rendered['ui']['video_url'][0])
    assert link.path == '/api/view' and not link.netloc
    query = parse_qs(link.query)
    assert query['type'] == ['output']
    assert rendered['ui']['video'] == [{k: v[0] for k,v in query.items()}]
    assert (tmp_path/query['subfolder'][0]/query['filename'][0]).is_file()
    assert rendered['result'] == (ref,)
    context.prompt_id = 'other'
    with pytest.raises(ValueError):
        preview.call_provider(video_url=ref)
    assert len(calls) == 3


def test_rejected_before_rpc(setup):
    registry, context, calls = setup
    context.list_index = -1
    with pytest.raises(ValueError):
        registry[GEN]().call_provider(prompt='test')
    context.list_index = 0
    for index, params in enumerate([{'callback_url': 'x'},
                                    {'reference_link_url': 'https://example.invalid'}]):
        context.node_id = str(index)
        with pytest.raises(ValueError):
            registry[GEN]().call_provider(**params)
    assert not calls


def test_qwen_v3_flattening(setup, monkeypatch):
    from deploy.provider_fields import AGENT
    registry, context, _ = setup
    calls = []

    class Agent:
        RETURN_TYPES = ('IMAGE', 'STRING', 'VIDEO')

        @classmethod
        def GET_NODE_INFO_V1(cls):
            return {'input': {
                'required': {'prompt': ('STRING',), 'skill_override': ('COMBO',), 'output_dir': ('STRING',)},
                'optional': {'reference_images': ('COMFY_AUTOGROW_V3', {'template': {}})},
                'hidden': {'prompt': 'PROMPT', 'unique_id': 'UNIQUE_ID'}}}

    def invoke(job, node, kind, params, **kwargs):
        calls.append(params)
        return None, 'text', []

    monkeypatch.setattr(sys.modules['provider_client'], 'invoke', invoke)
    registry[AGENT] = Agent
    worker.install(registry, {AGENT})
    adapter = registry[AGENT]()
    schema = adapter.INPUT_TYPES()
    assert list(schema['required']) == ['prompt', 'skill_override', 'output_dir']
    assert 'hidden' not in schema
    assert schema['optional']['reference_images.image15'][0] == 'IMAGE'
    params = {'prompt': 'sample', 'skill_override': 'demo', 'output_dir': 'ComfyUI-LLM-Agent',
              'reference_images.image0': object()}
    assert adapter.call_provider(**params) == (None, 'text', [])
    assert calls == [params]


def test_dynamic_media_types():
    from deploy.provider_fields import HAPPY, OMNI
    schema = worker.Ports(OMNI, {'model': ('COMBO',)})
    assert schema.get('asset_50')[0] == 'STRING' and 'asset_51' not in schema
    assert schema.get('image_30')[0] == 'IMAGE' and 'image_31' not in schema
    assert 'image_00' not in schema and 'video_11' not in schema
    assert schema.get('audio_10')[0] == 'AUDIO'
    schema = worker.Ports(HAPPY, {})
    assert 'image_50' in schema and 'asset_01' not in schema
    assert 'video_01' in schema and 'audio_02' in schema


@pytest.mark.parametrize('kind,expected', [
    ('ComfyUI-Seedance Preview Video','Seedance_20261230_112030'),
    ('Wan 3.0 API Preview Video','video/Wan3_20261230_112030'),
    ('MiniMax H3 Preview Video','video/MiniMax_20261230_112030'),
    ('Comfyui-Kling-Wrapper Preview Video','video/Kling_20261230_112030'),
    (worker.CONCAT,'video/20261230-112030'),
    ('ComfyUI-LLM Concat Video Files','video/Drama60s'),
])
def test_publish_names(kind,expected,tmp_path,monkeypatch,setup):
    from deploy import pool_media
    root = tmp_path/'output'
    source = root/'.video_temp'/'tmp123.mp4'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'video')
    refs = SimpleNamespace(resolve=lambda _:source,published=set())
    now = worker.datetime(2026,12,30,11,20,30)
    monkeypatch.setattr(worker,'datetime',SimpleNamespace(now=lambda tz:now))
    for tail in (['','_001'] if kind==worker.CONCAT else ['_00001_','_00002_']):
        result = worker.publish_video(refs,'ref',kind,{},root)
        file = root/result['subfolder']/result['filename']
        assert file == root/(expected+tail+'.mp4') and file.read_bytes()==source.read_bytes()
    assert set(pool_media.outputs(tmp_path)) == {('output',n) for n in refs.published}


def test_concat_prefix():
    name = 'ComfyUI-LLM Concat Video Files'
    assert worker.video_prefix(name,dict(filename_prefix='my/final'),None)=='my/final'
    for bad in ('../evil','/absolute','bad/../name','a//b','bad:','x'*201):
        with pytest.raises(ValueError):worker.video_prefix(name,dict(filename_prefix=bad),None)


def test_adapter_controls():
    from deploy.provider_worker import parameters
    schema={'required':{'prompt':('STRING',)},'optional':{'api_key':('STRING',),'base_url':('STRING',)}}
    assert parameters(schema,dict(prompt='/tmp/example',api_key=''),'Remote')=={'prompt':'/tmp/example'}
    for key in ('api_key','base_url'):
        with pytest.raises(ValueError):
            parameters(schema,{key:'override'},'Remote')
