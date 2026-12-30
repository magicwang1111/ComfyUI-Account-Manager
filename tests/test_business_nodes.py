import json
import pytest
from aiohttp import web
from deploy import business_nodes as nodes


def graph(name, **fields):
    return {'1': {'class_type': name, 'inputs': fields}}


def test_registry():
    assert sum(len(classes) for _, classes in nodes.TABLE)==len(nodes.PROVIDERS)==150
    assert set(nodes.COMPAT) <= nodes.PROVIDERS.keys()


def test_all_deployed_nodes_go_to_native_validation(tmp_path):
    for kind in nodes.PROVIDERS:
        from business_inputs import sample
        nodes.check_prompt(graph(kind, **sample(kind,tmp_path)), tmp_path)


def test_media(tmp_path):
    (tmp_path/'folder').mkdir()
    for name, (key, ext) in nodes.LOADERS.items():
        relative = 'folder/' + 'b'*32 + '.' + ext
        (tmp_path/relative).touch(exist_ok=True)
        nodes.check_prompt(graph(name, **{key:relative}), tmp_path)
        for bad in ('missing', str(tmp_path/relative), '../other.png'):
            with pytest.raises(web.HTTPBadRequest):
                nodes.check_prompt(graph(name, **{key:bad}), tmp_path)
    nodes.check_prompt(graph('SaveVideo', filename_prefix='视频/片段（1）'), tmp_path)
    nodes.check_prompt(graph('SaveVideo', filename_prefix=['3',0]), tmp_path)
    nodes.check_prompt(graph('LoadImage', image=['2',0]), tmp_path)


def test_sanitized_schema():
    fields={'api_key':['STRING',{'default':'sample'}], 'folder':['COMBO,STRING',{'options':['temp']}],
            'max_tokens':['INT',{'default':20}]}
    out=nodes.sanitize({'Load Image Batch':{'input':{'required':fields}}})['Load Image Batch']['input']['required']
    assert out['folder'][1]['options']==['input']
    assert out['api_key'][1]['default']==''
    assert out['max_tokens']==fields['max_tokens']

@pytest.mark.parametrize('kind,field,filename',[
    ('LoadImage','image','图 01（模特）.JPEG'),('LoadAudio','audio','配音 1.m4a'),
    ('LoadAudio','audio','配音 1.MP3'),('LoadVideo','file','短剧.1.mp4'),
    ('VHS_LoadVideo','video','样例(1).MOV')])
def test_legacy_media(tmp_path,kind,field,filename):
    from monitor.canvas_business import clean_prompt, FORMATS
    assert FORMATS==nodes.FORMATS
    (tmp_path/filename).touch()
    body=graph(kind,**{field:filename})
    assert clean_prompt({'prompt':body})['prompt']['1']['inputs'][field]==filename
    nodes.check_prompt(body,tmp_path)
    (tmp_path/filename).unlink()
    with pytest.raises(web.HTTPBadRequest) as exc:
        nodes.check_prompt(body,tmp_path)
    assert json.loads(exc.value.text)==dict(error='media_missing',node_id='1',field=field)


def test_legacy_manifest(tmp_path):
    from monitor.canvas_business import clean_prompt
    files=[('image','asset.jpg'),('audio','配音.mp3'),('video','movie.mp4')]
    for kind,name in files:
        (tmp_path/name).touch()
    data=dict(version=1,items=[{'kind':kind,'file':name} for kind,name in files])
    body=clean_prompt({'prompt':graph('MediaInput.Files',manifest=json.dumps(data))})['prompt']
    nodes.check_prompt(body,tmp_path)
    (tmp_path/'movie.mp4').unlink()
    with pytest.raises(web.HTTPBadRequest) as exc:
        nodes.check_prompt(body,tmp_path)
    assert json.loads(exc.value.text)['field']=='manifest.items[2].file'


def test_no_links(tmp_path):
    import os
    root=tmp_path/'in'
    root.mkdir()
    outside=tmp_path/'asset.jpg'
    outside.touch()
    os.link(outside,root/'test.jpg')
    with pytest.raises(web.HTTPBadRequest):
        nodes.check_prompt(graph('LoadImage',image='test.jpg'),root)
    try:
        (root/'alias.jpg').symlink_to(outside)
    except OSError:
        return
    with pytest.raises(web.HTTPBadRequest):
        nodes.check_prompt(graph('LoadImage',image='alias.jpg'),root)
