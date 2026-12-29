from pathlib import Path
import pytest
from aiohttp import web
from deploy import business_nodes as nodes


def graph(name, **fields):
    return {'1': {'class_type': name, 'inputs': fields}}


def test_registry():
    assert sum(len(classes) for _, _, classes in nodes.TABLE) == len(nodes.PROVIDERS)
    assert not nodes.CPU & nodes.GATEWAY
    assert set(nodes.COMPAT) <= nodes.CPU
    assert all(name in nodes.GATEWAY for name in nodes.PROVIDERS if name.endswith(' Preview Video'))


def test_gateway_preflight(tmp_path):
    for kind in nodes.GATEWAY:
        nodes.check_prompt(graph(kind), tmp_path, preflight=True)
        with pytest.raises(web.HTTPServiceUnavailable):
            nodes.check_prompt(graph(kind), tmp_path)
    with pytest.raises(web.HTTPForbidden):
        nodes.check_prompt(graph('unlisted'), tmp_path, preflight=True)


def test_media(tmp_path):
    (tmp_path/'folder').mkdir()
    for name, (key, ext) in nodes.LOADERS.items():
        relative = 'folder/' + 'b'*32 + '.' + ext
        (tmp_path/relative).touch(exist_ok=True)
        nodes.check_prompt(graph(name, **{key:relative}), tmp_path)
        for bad in ('missing', str(tmp_path/relative), ['2',0]):
            with pytest.raises(web.HTTPBadRequest):
                nodes.check_prompt(graph(name, **{key:bad}), tmp_path)
    nodes.check_prompt(graph('SaveVideo', filename_prefix='视频/片段（1）'), tmp_path)
    with pytest.raises(web.HTTPBadRequest):
        nodes.check_prompt(graph('SaveVideo', filename_prefix=['3',0]), tmp_path)


def test_sanitized_schema():
    fields={'api_key':['STRING',{'default':'sample'}], 'folder':['COMBO,STRING',{'options':['temp']}],
            'max_tokens':['INT',{'default':20}]}
    out=nodes.sanitize({'Load Image Batch':{'input':{'required':fields}}})['Load Image Batch']['input']['required']
    assert out['folder'][1]['options']==['input']
    assert out['api_key'][1]['default']==''
    assert out['max_tokens']==fields['max_tokens']
