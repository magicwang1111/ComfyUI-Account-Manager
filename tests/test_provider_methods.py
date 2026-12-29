import pytest

from deploy import provider_methods as methods
from monitor.canvas_business import FIELDS


def fixture(name):
    torch = pytest.importorskip('torch')
    impl, fields, layout = methods.METHODS[name]
    image = torch.rand(1, 32, 48, 3)
    values, specs = {}, {}
    for key in fields.split():
        if key in ('image', 'images'):
            values[key], specs[key] = image, ('IMAGE',)
        elif key in methods.LIMITS:
            values[key], specs[key] = 1, ('INT',)
        elif key in ('prompt', 'user_prompt', 'system_prompt'):
            values[key], specs[key] = '第一行\n第二行', ('STRING',)
        elif key in ('web_search', 'include_thoughts'):
            values[key], specs[key] = False, ('BOOLEAN',)
        else:
            values[key], specs[key] = 'choice', (['choice'],)
    called = []

    def generate(self, **params):
        called.append(params)
        output = tuple({'I': image, 'T': 'text', 'X': 'private data'}[k] for k in layout)
        return {'ui': {'private': 'data'}, 'result': output}

    async def async_generate(self, **params):
        return generate(self, **params)['result']

    cls = type(impl, (), dict(FUNCTION='generate', INPUT_TYPES=staticmethod(lambda: {'required': specs}),
                              generate=async_generate if 'LLM' in name else generate))
    return {name: cls}, values, called


@pytest.mark.parametrize('name', sorted(methods.SUPPORTED))
def test_simulated_providers(name, tmp_path):
    registry, values, called = fixture(name)
    assert set(values) <= set(FIELDS[name])
    result = methods.invoke(registry, name, values, tmp_path)
    assert called == [values]
    assert type(result) is tuple
    for token, item in zip(methods.METHODS[name][2], result, strict=True):
        if token == 'X':
            assert item == '{}'
        elif token == 'T':
            assert item == 'text'
        else:
            assert tuple(item.shape) == (1, 32, 48, 3)


def test_reject_before_invocation(tmp_path):
    name = 'ComfyUI-GPT-image Edit'
    registry, params, called = fixture(name)
    for key, value in [('model_override', 'custom'), ('api_key', 'test'), ('endpoint', 'test'),
                       ('model', 'custom'), ('images', 'file.mp4'), ('prompt', 'https://example.invalid'),
                       ('n', True), ('n', 12), ('prompt', '/tmp/other')]:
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
    with pytest.raises(ValueError):
        methods.invoke(registry, name, dict(params, web_search=True), tmp_path)
    assert not called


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
