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
    assert out['front'] and out['number']==-5 and out['extra_data']=={'extra_pnginfo':{'workflow':{}}}
    assert 'extra_data' in body and out['prompt']['7:2']['inputs']=={'images.image0':['7:1',0]}


def test_media_preflight():
    raw=json.dumps({'version':1,'items':[{'file':'a'*32+'.png','kind':'image','other':'discard'}],'settings':{'quality':90}})
    body=graph(node('MediaInput.Files',manifest=raw), node('MediaInput.Bind',media=['1',0],prompt='图1',stage='both'),
               node('QwenImageAPI',prompt=['2',0],api_key='',base_url='',protocol='dashscope'))
    clean=clean_prompt(body)
    assert clean['prompt']['1']['inputs']['manifest']==raw and 'api_key' not in clean['prompt']['3']['inputs']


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
    {}, graph(node('CR Text',text='x',_am_workspace='fake')),
    graph(node('QwenImageAPI',api_key='private')), graph(node('QwenImageAPI',base_url='https://example.org')),
])
def test_protected_inputs(body):
    with pytest.raises(ValueError):
        clean_prompt(body)


@pytest.mark.parametrize('body',[
    graph(node('CR Text',text='https://example.org/test '+('a'*70000))),
    graph(node('ComfyUI-LLM Gemini 4 Agent',prompt='https://example.org/video')),
    graph(node('VHS_VideoCombine',format='video/other',frame_rate=144,meta_batch=['1',0])),
    graph(node('ImageResizeKJv2',device='cuda',width=['2',0],height=5000),node('Int',value=1920)),
    graph(node('EmptyImage',width=4096,height=4096,batch_size=9)),
    graph(node('PreviewImage',images=['2',0])),graph(node('ImagePass',image=['2',0]),node('ImagePass',image=['1',0])),
    graph(node('SimpleCalculatorKJ',expression='a**b')),
    graph(node('ComfyUI-Seedance 2.5 Omni-to-Video',prompt='镜头 /转场',duration=15,asset_01=['2',0])),
    graph(*(node('CR Text',text='x') for _ in range(257))),
])
def test_native_parameters_pass_both_layers(body,tmp_path):
    from deploy.business_nodes import check_prompt
    out=clean_prompt(body)['prompt']
    check_prompt(out,tmp_path)
    assert out==body['prompt']


def test_video_frame_cap_is_unchanged(tmp_path):
    from deploy.business_nodes import check_prompt
    (tmp_path/'clip.mp4').touch()
    for cap in (0,500):
        out=clean_prompt(graph(node('VHS_LoadVideo',video='clip.mp4',frame_load_cap=cap)))['prompt']
        check_prompt(out,tmp_path)
        assert out['1']['inputs']['frame_load_cap']==cap


def test_partial_execution_and_links(tmp_path):
    from deploy.business_nodes import check_prompt, install
    from deploy.pool_media import inputs
    from types import SimpleNamespace
    registry = {'NewPlugin':object(),'CR Text':object()}
    original = registry.copy()
    install(SimpleNamespace(NODE_CLASS_MAPPINGS=registry))
    assert all(registry[k] is v for k,v in original.items())
    body = graph(node('CR Text',text='title'),node('SaveImage',filename_prefix=['1',0]),
                 node('LoadImage',image='missing.png'),node('PreviewImage',images=['3',0]),
                 node('NewPlugin',skill=['1',0],skill_override=['1',0],prompt_name=['1',0],model_override='original'))
    for targets in (['2'], [], ['unknown']):
        out = clean_prompt(dict(body,partial_execution_targets=targets))
        assert out['partial_execution_targets']==targets and out['prompt']==body['prompt']
        check_prompt(out['prompt'],tmp_path,targets)
        assert inputs(out['prompt'],tmp_path,targets)==[]
    from aiohttp import web
    with pytest.raises(web.HTTPBadRequest) as error:
        check_prompt(body['prompt'],tmp_path,['4'])
    assert error.value.status == 400


def test_gateway_forwards_native_inputs():
    values=dict(token=['2',0],endpoint='https://example.org',base_url='user data',
                audio_file='sample.wav',video_file=7,local_video=False,folder=['7',3],
                input_path='/tmp/example',root='..',unique_id=5,extra_pnginfo={},
                custom=[1,2,3],__name='ok',dynamic={'mode':-12345678})
    body=graph(node('Custom Plugin',**values),node('Load Image Batch',folder=['1',0],pattern=['1',1]),
               node('MediaInput.Files',manifest=['1',2]),node('LoadImage',image='image.mp3'))
    body['prompt']['1']['is_changed']=[1]
    assert clean_prompt(body)==body


def test_file_checks_at_owner(tmp_path):
    from deploy.business_nodes import check_prompt
    from aiohttp import web
    for obj in (node('SaveImage',filename_prefix='../outside'),node('Load Image Batch',folder='output [output]'),
                node('Load Image Batch',folder='input',pattern='../*.png'),node('LoadImage',image='/test.png')):
        result=clean_prompt(graph(obj))
        with pytest.raises(web.HTTPBadRequest):
            check_prompt(result['prompt'],tmp_path)
    for selector in ('[a-z]*.png',['2',0]):
        check_prompt(graph(node('Load Image Batch',folder='input',pattern=selector))['prompt'],tmp_path)
