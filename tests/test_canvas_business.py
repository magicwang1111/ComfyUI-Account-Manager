import json

import pytest
from monitor.canvas_business import clean_prompt, GatewayRequired, FIELDS, CPU, GATEWAY


def node(kind,**inputs):
    return dict(class_type=kind,inputs=inputs,_meta={'title':'private'})


def graph(*nodes):
    return {'prompt':{str(index):value for index,value in enumerate(nodes,1)}}


def test_manifest_matches_registry():
    assert set(FIELDS)==CPU|GATEWAY
    for kind in GATEWAY:
        with pytest.raises(GatewayRequired):
            clean_prompt(graph(node(kind)))
        assert clean_prompt(graph(node(kind)),preflight=True)['prompt']['1']['class_type']==kind
        assert clean_prompt(graph(node(kind)),enabled={kind})['prompt']['1']['class_type']==kind


def test_browser_subgraph():
    body=dict(client_id='42-UUID',front=True,number=-5,extra_data={'extra_pnginfo':{'workflow':{}},'auth':'private'},
              prompt={'7:1':node('EmptyImage',width=1024,height=512,batch_size=1,color=0),
                      '7:2':node('BatchImagesNode',**{'images.image0':['7:1',0]}),
                      '3':node('PreviewImage',images=['7:2',0])})
    out=clean_prompt(body)
    assert set(out)=={'client_id','prompt'} and 'private' not in json.dumps(out)
    assert 'extra_data' in body and out['prompt']['7:2']['inputs']=={'images.image0':['7:1',0]}


def test_media_preflight():
    raw=json.dumps({'version':1,'items':[{'file':'a'*32+'.png','kind':'image','other':'discard'}],'settings':{'quality':90}})
    body=graph(node('MediaInput.Files',manifest=raw), node('MediaInput.Bind',media=['1',0],prompt='图1',stage='both'),
               node('QwenImageAPI',prompt=['2',0],api_key='',base_url='',protocol='dashscope'))
    clean=clean_prompt(body,preflight=True)
    assert 'discard' not in json.dumps(clean) and 'api_key' not in clean['prompt']['3']['inputs']
    with pytest.raises(GatewayRequired):
        clean_prompt(body)
    assert clean==clean_prompt(body,enabled={'QwenImageAPI'})


@pytest.mark.parametrize('body',[
    graph(node('LoadImage',image='1'*32+'.png'),node('Get resolution [Crystools]',image=['1',0])),
    graph(node('CR Text',text='测试'),node('Show any [Crystools]',any_value=['1',0],console=False,display=True,prefix='')),
    graph(node('Load Image Batch',folder='input',pattern='a'*32+'.png',mode='single_image',seed=0,index=0,allow_RGBA_output=False,filename_text_extension=True)),
    graph(node('LoadAudio',audio='f'*32+'.wav'),node('Audio Cut (mtb)',audio=['1',0],offset=100.,length=350.),
          node('SaveAudio',audio=['2',0],filename_prefix='合成/测试')),
    graph(node('LoadVideo',file='素材/'+'f'*32+'.mp4'),node('Video Preprocess Remove Audio',video=['1',0]),
          node('SaveVideo',video=['2',0],filename_prefix='synthetic',format='mp4',codec='h264')),
    graph(node('SimpleCalculatorKJ',expression='1 + 2')),
])
def test_cpu_graph(body):
    cleaned=clean_prompt(body)
    assert all(cleaned['prompt'][key]['inputs']==value['inputs'] for key,value in body['prompt'].items())


@pytest.mark.parametrize('body',[
    {},graph(node('Unknown')), graph(node('CR Text',text='x',extra_pnginfo='hidden')),
    graph(node('QwenImageAPI',api_key='private')), graph(node('QwenImageAPI',base_url='https://example.org')),
    graph(node('CR Text',text='https://example.org/test')),
    graph(node('LoadImage',image='image.png')), graph(node('LoadImage',image='/test.png')),
    graph(node('Load Image Batch',folder='output [output]')), graph(node('SaveImage',filename_prefix='../other')),
    graph(node('MediaInput.Files',manifest=json.dumps(dict(version=1,items=[dict(file='test.png',kind='image')])))),
    graph(node('VHS_VideoCombine',format='other')),graph(node('ImageResizeKJv2',device='cuda',width=256,height=256)),
    graph(node('EmptyImage',width=4096,height=4096,batch_size=8)),graph(node('EmptyImage',width=True,height=100)),
    graph(node('PreviewImage',images=['2',0])),graph(node('ImagePass',image=['2',0]),node('ImagePass',image=['1',0])),
    graph(node('SimpleCalculatorKJ',expression='a**b')), graph(node('Audio Cut (mtb)',length=float('nan'))),
])
def test_reject_outside_policy(body):
    with pytest.raises(ValueError):
        clean_prompt(body,preflight=True)
