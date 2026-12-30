import pytest

from deploy import provider_methods as methods
from deploy.business_nodes import PROVIDERS


class FakeVideo:
    def __init__(self, source):
        self.source = source

    def get_stream_source(self):
        return self.source


def fixture(name, root=None):
    torch = pytest.importorskip('torch')
    impl, fields, layout = methods.METHODS[name]
    image = torch.rand(1, 32, 48, 3)
    values, specs = {}, {}
    for key in fields.split():
        if key in ('image', 'images'):
            values[key], specs[key] = image, ('IMAGE',)
        elif key in methods.INTEGER_FIELDS:
            values[key], specs[key] = 1, ('INT',)
        elif key == 'video':
            source = root/'sample.mp4'
            if name.endswith(' ASR'):
                import av
                with av.open(str(source), 'w') as output:
                    audio = output.add_stream('aac', rate=16000)
                    audio.layout = 'mono'
                    frame = av.AudioFrame(format='fltp', layout='mono', samples=1600)
                    frame.sample_rate = 16000
                    frame.planes[0].update(bytes(frame.planes[0].buffer_size))
                    for packet in audio.encode(frame) + audio.encode():
                        output.mux(packet)
            else:
                source.write_bytes(b'tested separately by the wire decoder')
            values[key], specs[key] = FakeVideo(str(source)), ('VIDEO',)
        elif key == 'voice_id':
            values[key], specs[key] = 'demo', ('STRING',)
        elif key in ('speed', 'volume'):
            values[key], specs[key] = 1.0, ('FLOAT',)
        elif key in ('prompt', 'user_prompt', 'system_prompt', 'text'):
            values[key], specs[key] = '第一行\n第二行', ('STRING',)
        elif key in ('web_search', 'include_thoughts', 'diarization', 'timestamps'):
            values[key], specs[key] = False, ('BOOLEAN',)
        else:
            values[key], specs[key] = 'choice', (['choice'],)
    called = []

    def generate(self, **params):
        called.append(params)
        sound = {'waveform': torch.rand(1, 1, 480), 'sample_rate': 24000}
        output = tuple({'I': image, 'A': sound, 'T': 'text', 'X': 'private data'}[k] for k in layout)
        return {'ui': {'private': 'data'}, 'result': output}

    async def async_generate(self, **params):
        return generate(self, **params)['result']

    method = methods.FUNCTIONS.get(name, 'generate')
    cls = type(impl, (), {'FUNCTION': method, 'INPUT_TYPES': staticmethod(lambda: {'required': specs}),
                          method: async_generate if 'LLM' in name else generate})
    return {name: cls}, values, called


@pytest.mark.parametrize('name', sorted(methods.SUPPORTED - methods.provider_video.VIDEO_NAMES - {methods.GROUP, methods.UPLOAD}))
def test_simulated_providers(name, tmp_path, monkeypatch):
    monkeypatch.setattr(methods, 'video_type', lambda: FakeVideo)
    monkeypatch.setenv('AM114_TTS_VOICES', 'demo')
    registry, values, called = fixture(name, tmp_path)
    assert name in PROVIDERS
    result = methods.invoke(registry, name, values, tmp_path)
    assert called == [values]
    assert type(result) is tuple
    for token, item in zip(methods.METHODS[name][2], result, strict=True):
        if token == 'X':
            assert item == '{}'
        elif token == 'A':
            assert item['sample_rate'] == 24000
        elif token == 'T':
            assert item == 'text'
        else:
            assert tuple(item.shape) == (1, 32, 48, 3)


def test_reject_before_invocation(tmp_path):
    name = 'ComfyUI-GPT-image Edit'
    registry, params, called = fixture(name)
    for key, value in [('model_override', 'custom'), ('api_key', 'test'), ('endpoint', 'test'),
                       ('model', 'custom'), ('images', 'file.mp4'),
                       ('n', True)]:
        with pytest.raises(ValueError):
            methods.invoke(registry, name, dict(params, **{key: value}), tmp_path)
    for other in ('ComfyUI-LLM Agent SDK', 'unknown', 'ComfyUI-LLM GPT'):
        with pytest.raises(ValueError):
            methods.invoke({other: registry[name]}, other, params, tmp_path)
    with pytest.raises(ValueError):
        methods.invoke(registry, name, {}, tmp_path)
    assert not called
    name = 'ComfyUI-Seedream 5.0 Lite'
    registry, params, called = fixture(name)
    methods.invoke(registry, name, dict(params, web_search=True), tmp_path)
    assert called[0]['web_search'] is True


def test_private_errors_and_outputs(tmp_path):
    name = 'ComfyUI-LLM DeepSeek'
    registry, params, _ = fixture(name)

    def fail(self, **kwargs):
        raise RuntimeError('private diagnostic')

    for impl in (fail, lambda self, **kw: ('/home/secret', 'debug'), lambda self, **kw: ('wrong layout',)):
        registry[name].generate = impl
        with pytest.raises(ValueError) as err:
            methods.invoke(registry, name, params, tmp_path)
        assert str(err.value) == 'Provider request or response unavailable'
        assert err.value.__context__ is None


def test_video_and_voice_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(methods, 'video_type', lambda: FakeVideo)
    approved = tmp_path/'task'
    approved.mkdir()
    name = 'ComfyUI-LLM Gemini'
    registry, params, called = fixture(name, tmp_path)
    with pytest.raises(ValueError):
        methods.invoke(registry, name, params, approved)
    with pytest.raises(ValueError):
        methods.invoke(registry, name, dict(params, original_mp4='sample.mp4'), tmp_path)
    assert not called
    name = 'MiniMaxTextToSpeech'
    monkeypatch.delenv('AM114_TTS_VOICES', raising=False)
    registry, params, called = fixture(name)
    with pytest.raises(ValueError):
        methods.invoke(registry, name, params, approved)
    assert not called


def test_asset_scope(tmp_path):
    from deploy.provider_fields import OMNI
    from deploy.provider_service import Assets
    schema = {'required': {'prompt': ('STRING',)}}
    cls = type('Seedance25OmniNode', (), {'INPUT_TYPES': staticmethod(lambda: schema)})
    other = tmp_path/'other'
    other.mkdir()
    original, foreign = Assets(tmp_path), Assets(other)
    ref = original.issue('asset', 'asset://synthetic')
    values = {'prompt': 'sample', 'asset_01': ref}
    prepared = methods.clean_inputs(cls, 'prompt', values, tmp_path, name=OMNI, assets=original)
    assert prepared['asset_01'] == 'asset://synthetic' and values['asset_01'] == ref
    with pytest.raises(ValueError):
        methods.clean_inputs(cls, 'prompt', values, other, name=OMNI, assets=foreign)
    with pytest.raises(ValueError):
        methods.clean_inputs(cls, 'prompt', prepared, tmp_path, name=OMNI, assets=original)


def test_native_prompt_reaches_plugin(tmp_path):
    name='ComfyUI-GPT-image Edit'
    registry,params,called=fixture(name)
    value='/tmp/other https://example.invalid?token=sample'
    methods.invoke(registry,name,dict(params,prompt=value),tmp_path)
    assert called[0]['prompt']==value


def test_native_new_widget(tmp_path):
    fields={'new_widget':('STRING',),'cfg_scale':('FLOAT',{'min':0,'max':1}),'endpoint':('STRING',)}
    cls=type('Plugin',(),{'INPUT_TYPES':staticmethod(lambda:{'required':{},'optional':fields})})
    values=dict(new_widget='https://example.org',cfg_scale=2.5)
    assert methods.clean_inputs(cls,'cfg_scale',values,tmp_path)==values
    with pytest.raises(ValueError):
        methods.clean_inputs(cls,'',{'endpoint':'override'},tmp_path)
