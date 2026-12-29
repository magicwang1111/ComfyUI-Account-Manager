import json

import pytest
from monitor.canvas_business import clean_prompt
from deploy.business_nodes import PROVIDERS


def node(kind,**inputs):
    return dict(class_type=kind,inputs=inputs,_meta={'title':'private'})


def graph(*nodes):
    return {'prompt':{str(index):value for index,value in enumerate(nodes,1)}}


def test_no_per_node_gate(tmp_path):
    from business_inputs import sample
    for kind in PROVIDERS:
        body = graph(node(kind, **sample(kind,tmp_path)))
        assert clean_prompt(body)['prompt']['1']['class_type'] == kind


def test_drama_dynamic_media_and_segments():
    body = graph(node('LoadImage',image='1'*32+'.png'),
                 node('ComfyUI-LLM Qwen Agent', skill_override='短剧原创剧本',output_dir='ComfyUI-LLM-Agent',
                      max_agent_turns=20,**{'reference_images.image0':['1',0]}),
                 node('HappyWan Preview Reference To Video',prompt=['2',1],image_01=['1',0]),
                 node('Wan 3.0 API Preview Video',video_url=['3',0]),
                 node('ComfyUI-Seedance Upload Asset',image=['1',0]),
                 node('ComfyUI-Seedance 2.5 Omni-to-Video',asset_01=['5',0]),
                 node('ComfyUI-Seedance Preview Video',video_url=['6',0]),
                 node('ComfyUI-LLM Timestamp Concat',video_1=['4',0],video_2=['7',0]))
    assert all(clean_prompt(body)['prompt'][key]['inputs']==row['inputs'] for key,row in body['prompt'].items())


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
    clean=clean_prompt(body)
    assert 'discard' not in json.dumps(clean) and 'api_key' not in clean['prompt']['3']['inputs']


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
    {},graph(node('')), graph(node('CR Text',text='x',extra_pnginfo='hidden')),
    graph(node('QwenImageAPI',api_key='private')), graph(node('QwenImageAPI',base_url='https://example.org')),
    graph(node('CR Text',text='https://example.org/test')),
    graph(node('LoadImage',image='image.mp3')), graph(node('LoadImage',image='/test.png')),
    graph(node('Load Image Batch',folder='output [output]')), graph(node('SaveImage',filename_prefix='../other')),
    graph(node('MediaInput.Files',manifest=json.dumps(dict(version=1,items=[dict(file='test.wav',kind='image')])))),
    graph(node('VHS_VideoCombine',format='other')),graph(node('ImageResizeKJv2',device='cuda',width=256,height=256)),
    graph(node('EmptyImage',width=4096,height=4096,batch_size=8)),graph(node('EmptyImage',width=True,height=100)),
    graph(node('PreviewImage',images=['2',0])),graph(node('ImagePass',image=['2',0]),node('ImagePass',image=['1',0])),
    graph(node('SimpleCalculatorKJ',expression='a**b')), graph(node('Audio Cut (mtb)',length=float('nan'))),
])
def test_reject_outside_policy(body):
    with pytest.raises(ValueError):
        clean_prompt(body)


def test_gemini_public_video_page():
    name='ComfyUI-LLM Gemini 4 Agent'
    link='https://www.tiktok.com/@demo/video/1234567890123456789'
    prompt='Read this public page '+link
    assert clean_prompt(graph(node(name,prompt=prompt)))['prompt']['1']['inputs']['prompt']==prompt
    for bad in (link+'?tracking=1',link+' '+link,link.replace('.com/', '.com.invalid/'),link+'/more'):
        with pytest.raises(ValueError):
            clean_prompt(graph(node(name,prompt=bad)))
    with pytest.raises(ValueError):
        clean_prompt(graph(node('ComfyUI-LLM Agent SDK',prompt=prompt)))
