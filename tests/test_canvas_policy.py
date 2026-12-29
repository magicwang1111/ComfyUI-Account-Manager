from copy import deepcopy

import pytest

from monitor.canvas_policy import CLASSES, DEFAULT_WORKFLOW, clean_prompt


def request():
    return dict(client_id='staff_1', prompt={
        '1': dict(class_type='EmptyImage', inputs=dict(width=512, height=320, batch_size=1, color=0x105EDA)),
        '2': dict(class_type='PreviewImage', inputs=dict(images=['1', 0])),
    })


def test_default_rebuild():
    body = request()
    body['extra_data'] = dict(extra_pnginfo=dict(workflow=deepcopy(DEFAULT_WORKFLOW), note='drop'), sid='drop')
    body['extra_data']['extra_pnginfo']['workflow']['nodes'][0]['properties']['extension'] = 'drop'
    body['prompt']['2']['_meta'] = {'title': 'drop'}
    body['front'] = True
    result = clean_prompt(body)
    assert result == dict(request(), extra_data=dict(extra_pnginfo=dict(workflow=DEFAULT_WORKFLOW)))
    body['prompt']['2']['inputs']['images'][0] = '2'
    assert result['prompt']['2']['inputs']['images'] == ['1', 0]


def test_image_chain():
    body = request()
    graph = body['prompt']
    graph['3'] = dict(class_type='LoadImage', inputs=dict(image='b'*32 + '.png'))
    for index, (kind, params) in enumerate([
        ('ImagePass', {}), ('ImageInvert', {}),
        ('ImageScale', dict(width=400, height=300, upscale_method='area', crop='center')),
        ('ImageCrop', dict(width=180, height=120, x=0, y=0)),
        ('ImageFlip', dict(flip_method='x-axis: vertically')),
        ('ImageRotate', dict(rotation='90 degrees')),
    ], start=4):
        graph[str(index)] = dict(class_type=kind, inputs=dict(image=[str(index-1), 0], **params))
    graph['10'] = dict(class_type='SaveImage', inputs=dict(filename_prefix='ComfyUI', images=['9', 0]))
    assert {node['class_type'] for node in graph.values()} == CLASSES
    assert clean_prompt(body) == body


@pytest.mark.parametrize('change', [
    dict(client_id=''), dict(client_id='a'*65), dict(client_id=['x']), dict(client_id='one/two'),
    dict(prompt={}), dict(prompt=[]), dict(extra_data=[]), dict(extra_data=dict(extra_pnginfo=5)),
    dict(extra_data=dict(extra_pnginfo=dict(workflow={'nodes': [dict(id=1, type='unknown')]}))),
])
def test_envelope(change):
    with pytest.raises(ValueError):
        clean_prompt(dict(request(), **change))


@pytest.mark.parametrize('change', [dict(width=True), dict(height=0), dict(width=2049),
    dict(batch_size=2), dict(color=2**24), dict(color=-1), dict(height=1.5), dict(hidden={})])
def test_bounds(change):
    body = request()
    body['prompt']['1']['inputs'].update(change)
    with pytest.raises(ValueError):
        clean_prompt(body)


@pytest.mark.parametrize('link', [['2', 0], ['1', False], ['9', 0], ['1', 1], [1, 0], '1'])
def test_edges(link):
    body = request()
    body['prompt']['2']['inputs']['images'] = link
    with pytest.raises(ValueError):
        clean_prompt(body)


@pytest.mark.parametrize('kind, fields', [
    ('ImagePass', dict(image=['1', 0])), ('LoadImage', dict(image='photo.png')),
    ('LoadImage', dict(image='../'+'b'*32+'.png')), ('ImageFlip', dict(flip_method='none', image=['1', 0])),
    ('Unknown', {}), ([], {}), ('ImageRotate', dict(rotation='180 degrees', image=['2', 0])),
])
def test_invalid_graph(kind, fields):
    body = request()
    body['prompt']['1'] = dict(class_type=kind, inputs=fields)
    with pytest.raises(ValueError):
        clean_prompt(body)


@pytest.mark.parametrize('prefix', ['A/B', 'name.png', 'C:', '%date%', 'a'*49, 'name [output]'])
def test_output(prefix):
    body = request()
    body['prompt']['2'] = dict(class_type='SaveImage', inputs=dict(images=['1', 0], filename_prefix=prefix))
    with pytest.raises(ValueError):
        clean_prompt(body)


def test_budget_and_disconnected():
    body = request()
    graph = body['prompt']
    graph['3'] = graph['1']
    with pytest.raises(ValueError):
        clean_prompt(body)
    for step in range(3, 34):
        graph[str(step)] = graph['2']
    with pytest.raises(ValueError):
        clean_prompt(body)
    del graph['33']
    assert clean_prompt(body) == body
    graph['1']['inputs'].update(width=2048, height=2048)
    with pytest.raises(ValueError):
        clean_prompt(body)
