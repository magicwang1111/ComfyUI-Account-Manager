import json
from types import SimpleNamespace
import pytest
from deploy import native_media as native, pool_media


def test_original_paths_and_identity(monkeypatch, tmp_path):
    registry = tmp_path/'accounts.json'
    registry.write_text(json.dumps({'a': 'alice', 'b': 'bob', 'c': '../other'}))
    monkeypatch.setenv('AM114_NATIVE_ACCOUNTS', str(registry))
    monkeypatch.setenv('AM114_NATIVE_PORT', '8180')
    monkeypatch.setattr(native, 'BASE', tmp_path.resolve())
    for path in ('input/alice', 'output', 'temp/8180/temp/alice'):
        (tmp_path/path).mkdir(parents=True)
    a = native.Account('a')
    assert a/'input' == tmp_path/'input/alice'
    assert a/'output' == tmp_path/'output'
    assert a/'temp' == tmp_path/'temp/8180/temp/alice'
    for token in ('c', 'unknown'):
        with pytest.raises(PermissionError):
            native.Account(token)
    job = '1'*32
    prefix = '/'.join(a.prefix(native.day(16*3600), job))
    assert prefix == '1970-01-02/alice/' + job
    a.authorize_output(prefix)
    with pytest.raises(PermissionError):
        native.Account('b').authorize_output(prefix)
    data = dict(video=[dict(type='output', filename='a.mp4', subfolder='video_1')],
                images=[dict(type='temp', filename='b.png')])
    result = pool_media.published(data, job, prefix)
    assert result['video'][0]['subfolder'] == prefix+'/video_1'
    assert result['images'][0]['subfolder'] == job


def test_history_owner():
    q = SimpleNamespace(history={})
    owners = {}
    row = ('j', 'a'*32, json.dumps(dict(prompt=[1,'j',{}, {}, []])))
    native.restore(q, owners, [row])
    assert owners['j'] == 'a'*32
    assert q.history['j']['prompt'][1] == 'j'
    with pytest.raises(ValueError):
        native.restore(q, owners, [row])
