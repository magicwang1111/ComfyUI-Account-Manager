"""Load the installed business plugins. ComfyUI validates node schemas at submission."""
import json
from pathlib import Path
import re

from aiohttp import web


# (installed repository, native class names)
TABLE = (
    ('ComfyUI-GPT-image', (
        'ComfyUI-GPT-image Edit',
    )),
    ('ComfyUI-LLM', (
        'ComfyUI-LLM Skill Prompt',
        'ComfyUI-LLM Split Segments',
        'ComfyUI-LLM Video Info',
        'ComfyUI-LLM Video Output',
    )),
    ('ComfyUI-LLM', (
        'ComfyUI-LLM Agent SDK',
        'ComfyUI-LLM Agent Task',
        'ComfyUI-LLM Bailian ASR',
        'ComfyUI-LLM Claude',
        'ComfyUI-LLM Concat Video Files',
        'ComfyUI-LLM DeepSeek',
        'ComfyUI-LLM GPT',
        'ComfyUI-LLM Gemini',
        'ComfyUI-LLM Gemini 4 Agent',
        'ComfyUI-LLM Qwen',
        'ComfyUI-LLM Qwen Agent',
        'ComfyUI-LLM Qwen Bailian',
        'ComfyUI-LLM Timestamp Concat',
    )),
    ('ComfyUI-MagicWrapper', (
        'MagicAudioSpeed',
        'MagicPromptSelect',
    )),
    ('ComfyUI-MediaInput', (
        'MediaInput.Batch',
        'MediaInput.Bind',
        'MediaInput.Collect',
        'MediaInput.Error',
        'MediaInput.Files',
        'MediaInput.Merge',
        'MediaInput.PickAudio',
        'MediaInput.PickImage',
        'MediaInput.PickVideo',
        'MediaInput.Tensor',
        'MediaInput.Text',
    )),
    ('ComfyUI-MiniMax-H3-API', (
        'MiniMax H3 Content Builder',
        'MiniMax H3 Context IR',
    )),
    ('ComfyUI-MiniMax-H3-API', (
        'MiniMax H3 Fast Generate Video',
        'MiniMax H3 Generate Video',
        'MiniMax H3 Max Generate Video',
        'MiniMax H3 Max Turbo Generate Video',
        'MiniMax H3 Preview Video',
    )),
    ('ComfyUI-Nanobanana', (
        'ComfyUI-Nanobanana Nano Banana 3 Save Image',
        'ComfyUI-Nanobanana Save Image',
    )),
    ('ComfyUI-Nanobanana', (
        'ComfyUI-Nanobanana Nano Banana 2',
        'ComfyUI-Nanobanana Nano Banana 2.1',
        'ComfyUI-Nanobanana Nano Banana 3 Advanced',
        'ComfyUI-Nanobanana Nano Banana 3 Save SVG',
        'ComfyUI-Nanobanana Nano Banana Pro',
    )),
    ('ComfyUI-Qwen-Image-Api', (
        'GoumeiAnalysisSheet',
        'GoumeiAutoDialogue',
        'GoumeiDialogue',
        'GoumeiMuteVideo',
        'GoumeiReferencePack',
        'GoumeiScenario',
        'GoumeiSelectLogoDetails',
        'GoumeiVideoPrompt',
    )),
    ('ComfyUI-Qwen-Image-Api', (
        'QwenImageAPI',
        'Wan27ImageAPI',
    )),
    ('ComfyUI-Seedance', (
        'ComfyUI-Seedance 2.5 Omni-to-Video',
        'ComfyUI-Seedance Asset Model-to-Video',
        'ComfyUI-Seedance Create Asset Group',
        'ComfyUI-Seedance First-Frame-to-Video',
        'ComfyUI-Seedance Multimodal-to-Video',
        'ComfyUI-Seedance Preview Video',
        'ComfyUI-Seedance Upload Asset',
        'ComfyUI-Seedance Voice Clone V3 TTS',
        'ComfyUI-Seedance Voice Clone V3 Train',
    )),
    ('ComfyUI-Seedream', (
        'ComfyUI-Seedream Save Image',
    )),
    ('ComfyUI-Seedream', (
        'ComfyUI-Seedream 5.0 Flash',
        'ComfyUI-Seedream 5.0 Lite',
        'ComfyUI-Seedream 5.0 Pro',
        'ComfyUI-Seedream 5.5',
    )),
    ('ComfyUI-Subtitle', (
        'TencentSubtitleBurn',
    )),
    ('ComfyUI-Super-Resolution', (
        'LASVideoSuperResolution',
        'TencentMPSVideoEnhance',
        'VolcengineVideoEnhance',
    )),
    ('ComfyUI-TTS', (
        'MiniMaxTextToSpeech',
        'MiniMaxVoiceClone',
    )),
    ('ComfyUI-Video-Preprocess', (
        'Video Preprocess Mask Faces',
        'Video Preprocess Preview',
        'Video Preprocess Remove Audio',
        'Video Preprocess Validate',
    )),
    ('ComfyUI-Video-Preprocess', (
        'Video Preprocess Detect Captions',
        'Video Preprocess Mask Faces (IMM)',
        'Video Preprocess Process Captions',
    )),
    ('ComfyUI-VideoHelperSuite', (
        'VHS_LoadVideo',
        'VHS_VideoCombine',
        'VHS_VideoInfo',
        'VHS_VideoInfoLoaded',
        'VHS_VideoInfoSource',
    )),
    ('ComfyUI-Wan3.0-API', (
        'HappyWan Preview Reference To Video',
        'Wan 3.0 API Preview Video',
        'Wan 3.0 API Reference To Video',
    )),
    ('Comfyui-Kling-Wrapper', (
        'Comfyui-Kling-Wrapper Custom Voice List Builder',
        'Comfyui-Kling-Wrapper Element List Builder',
        'Comfyui-Kling-Wrapper Lip Sync Audio Input',
    )),
    ('Comfyui-Kling-Wrapper', (
        'Comfyui-Kling-Wrapper Advanced Element Create',
        'Comfyui-Kling-Wrapper Clothing Dupe',
        'Comfyui-Kling-Wrapper Custom Voice Create',
        'Comfyui-Kling-Wrapper Image2Video',
        'Comfyui-Kling-Wrapper Kling 4.0 OmniVideo',
        'Comfyui-Kling-Wrapper Kling 4.5 Draft2Video',
        'Comfyui-Kling-Wrapper Kling 4.5 Image2Video',
        'Comfyui-Kling-Wrapper Kling 4.5 Reference2Video',
        'Comfyui-Kling-Wrapper Kling 4.5 Text2Video',
        'Comfyui-Kling-Wrapper Kling Video History',
        'Comfyui-Kling-Wrapper Kling Video Task Query',
        'Comfyui-Kling-Wrapper Lip Sync',
        'Comfyui-Kling-Wrapper Motion Control',
        'Comfyui-Kling-Wrapper Multi Images To Video',
        'Comfyui-Kling-Wrapper Multi Modal Video Edit',
        'Comfyui-Kling-Wrapper Preview Video',
        'Comfyui-Kling-Wrapper Text2Video',
    )),
    ('am114-compat', (
        'Audio Cut (mtb)',
        'CR Text',
        'Get resolution [Crystools]',
        'Show any [Crystools]',
        'easy mathInt',
        'easy showAnything',
    )),
    ('comfy_extras', (
        'BatchImagesNode',
        'ConcatenateVideo',
        'ImageCrop',
        'ImageFlip',
        'ImageRotate',
        'JoinImageWithAlpha',
        'LoadAudio',
        'LoadVideo',
        'PreviewAny',
        'PreviewAudio',
        'PrimitiveStringMultiline',
        'ResolutionSelector',
        'SaveAudio',
        'SaveAudioMP3',
        'SaveVideo',
        'StringConcatenate',
        'TrimAudioDuration',
        'Video Slice',
    )),
    ('comfyui-kjnodes', (
        'ImageBatchMulti',
        'ImageConcatMulti',
        'ImagePass',
        'ImageResizeKJv2',
        'SimpleCalculatorKJ',
        'StringConstantMultiline',
    )),
    ('nodes', (
        'EmptyImage',
        'ImageBatch',
        'ImageInvert',
        'ImageScale',
        'LoadImage',
        'PreviewImage',
        'SaveImage',
    )),
    ('was-node-suite-comfyui', (
        'Load Image Batch',
        'Text Concatenate',
        'Text Multiline',
    )),
)

PROVIDERS = {name: source for source, names in TABLE for name in names}


class Compatible:
    CATEGORY = '114/CPU'
    RELATIVE_PYTHON_MODULE = 'custom_nodes.am114-compat'
    FUNCTION = 'run'


class Text(Compatible):
    RETURN_TYPES = ('STRING','STRING')
    RETURN_NAMES = ('text','show_help')

    @classmethod
    def INPUT_TYPES(cls):
        return {'required': {'text':('STRING',{'multiline':True, 'default':''})}}

    def run(self,text):
        return text, 'CR Text 路 multiline text'


class Show(Compatible):
    RETURN_TYPES = ()
    OUTPUT_NODE = True

    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{}, 'optional':{'any_value':('*',), 'console':('BOOLEAN',{'default':False}),
                                            'display':('BOOLEAN',{'default':True}), 'prefix':('STRING',{'default':''})}}

    def run(self,any_value=None,console=False,display=True,prefix=''):
        # Display in the employee's canvas only, never in shared service logs.
        text = str(any_value) if type(any_value) in (str,int,float,bool,type(None)) else type(any_value).__name__
        return {'ui':{'text':[(prefix+text)[:32768] if display else '']},'result':()}


class EasyShow(Show):
    RETURN_TYPES = ('*',)

    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{},'optional':{'anything':('*',)}}

    def run(self, anything=None):
        return dict(super().run(anything), result=(anything,))


class Resolution(Compatible):
    RETURN_TYPES = ('INT','INT')
    RETURN_NAMES = ('width','height')
    OUTPUT_NODE = True

    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{'image':('IMAGE',)}}

    def run(self,image):
        h,w = image.shape[1:3]
        return {'ui':{'text':[f'{w}x{h}']},'result':(w,h)}


class AudioCut(Compatible):
    RETURN_TYPES = ('AUDIO',)

    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{'audio':('AUDIO',),'length':('FLOAT',{'default':1000.,'min':0.,'max':999999.}),
                            'offset':('FLOAT',{'default':0.,'min':0.,'max':999999.})}}

    def run(self,audio,length,offset):
        scale = audio['sample_rate']/1000
        start = int(offset*scale)
        return (dict(sample_rate=audio['sample_rate'],waveform=audio['waveform'][...,start:start+int(length*scale)]),)


class Integer(Compatible):
    RETURN_TYPES = ('INT',)

    @classmethod
    def INPUT_TYPES(cls):
        return {'required':{'a':('INT',), 'b':('INT',), 'operation':(['add','subtract','multiply','divide','modulo','power'],)}}

    def run(self,a,b,operation):
        import operator
        if operation=='power' and not 0<=b<=31:
            raise ValueError('Power outside CPU limit')
        result = dict(add=operator.add,subtract=operator.sub,multiply=operator.mul,divide=operator.floordiv,
                      modulo=operator.mod,power=operator.pow)[operation](a,b)
        if not -(1<<63) <= result < (1<<63):
            raise ValueError('Integer overflow')
        return (result,)


COMPAT = {'CR Text':Text,'Show any [Crystools]':Show,'Get resolution [Crystools]':Resolution,
          'Audio Cut (mtb)':AudioCut,'easy mathInt':Integer,'easy showAnything':EasyShow}


def origin(cls):
    module = getattr(cls, 'RELATIVE_PYTHON_MODULE', 'nodes')
    kind,_,plugin = module.partition('.')
    return plugin if kind=='custom_nodes' else kind


def install(nodes):
    registry = nodes.NODE_CLASS_MAPPINGS
    registry.update(COMPAT)
    for name in list(registry):
        if origin(registry[name]) != PROVIDERS.get(name):
            del registry[name]
    missing = sorted(PROVIDERS.keys()-registry.keys())
    if missing:
        raise RuntimeError(f'Missing reviewed classes: {missing}')


SENSITIVE = re.compile(r'api.?key|secret|credential|password|authorization|access.?token|bearer|endpoint|base.?url|api.?url|private.?key|cookie|^token$|output_dir|input_path',re.I)
PATH = re.compile(r'(?:^/|[A-Za-z]:[\\/]|://|/(?:etc|tmp|home|usr|runtime|core|var|root)/|BEGIN PRIVATE KEY)')


def scrub(value):
    if isinstance(value,dict):
        return {k:scrub(v) for k,v in value.items()}
    if isinstance(value,list):
        return [scrub(item) for item in value]
    if isinstance(value,str) and PATH.search(value):
        return ''
    return value


def sanitize(info):
    public = scrub(info)
    for name, row in public.items():
        for group in row.get('input',{}).values():
            for field,spec in group.items():
                if SENSITIVE.search(field) and isinstance(spec,list):
                    if spec and isinstance(spec[0],list):
                        spec[0]=[]
                    if len(spec)>1 and isinstance(spec[1],dict):
                        spec[1]={'default':''}
                if name=='Load Image Batch' and field=='folder' and len(spec)>1:
                    spec[1]['options']=['input']
                    spec[1]['default']='input'
    return public


LOADERS = {'LoadImage':('image','png'), 'LoadAudio':('audio','wav'), 'LoadVideo':('file','mp4'),
           'VHS_LoadVideo':('video','mp4')}



# Same formats as the canvas media service. Old input names and regenerated
# upload IDs share a namespace inside the employee's private input directory.
FORMATS = {'png':frozenset('png jpg jpeg webp bmp gif'.split()),
           'wav':frozenset('wav flac ogg mp3 m4a aac opus'.split()),
           'mp4':frozenset('mp4 mov webm mkv avi'.split())}


def valid_upload(value,ext):
    if not isinstance(value,str) or not 1<=len(value)<=300:
        return False
    parts=value.split('/')
    return (len(parts)<=6 and all(re.fullmatch(r'[\w()（） -][\w()（） .,-]{0,189}',p) and p==p.strip(' .')
                                 and len(p.encode('utf8'))<=255 for p in parts)
            and parts[-1].rpartition('.')[2].lower() in FORMATS[ext] and '.' in parts[-1])

MEDIA = {'image':'png','audio':'wav','video':'mp4'}


def check_file(directory,node_id,field,value,ext):
    def fail():
        raise web.HTTPBadRequest(content_type='application/json',text=json.dumps({
            'error':'media_missing','node_id':node_id,'field':field}))
    if not valid_upload(value,ext):
        fail()
    try:
        target=directory
        for part in value.split('/'):
            target=target/part
            if target.is_symlink():
                fail()
        if (not target.resolve(strict=True).is_relative_to(directory.resolve(strict=True))
                or not target.is_file() or target.stat().st_nlink!=1):
            fail()
    except (OSError,RuntimeError):
        fail()


def check_prompt(graph,directory):
    if not isinstance(graph,dict) or not 1 <= len(graph) <= 256:
        raise web.HTTPBadRequest()
    for node_id,node in graph.items():
        if not isinstance(node,dict) or not isinstance(node.get('inputs'),dict):
            raise web.HTTPBadRequest()
        name, fields = node.get('class_type'), node['inputs']
        if not isinstance(name,str):
            raise web.HTTPBadRequest()
        if name in LOADERS:
            key,ext=LOADERS[name]
            check_file(directory,node_id,key,fields.get(key),ext)
        if name=='MediaInput.Files' and 'manifest' in fields:
            try:
                data=json.loads(fields['manifest'])
                items=data['items']
                if not isinstance(items,list) or len(items)>100:
                    raise ValueError
                for index,item in enumerate(items):
                    filename=item['file']
                    if not filename:
                        continue
                    if not isinstance(filename,str) or '/' in filename:
                        raise ValueError
                    check_file(directory,node_id,f'manifest.items[{index}].file',filename,MEDIA[item['kind']])
            except (KeyError,TypeError,ValueError,RecursionError):
                raise web.HTTPBadRequest() from None
        if 'filename_prefix' in fields:
            prefix=fields['filename_prefix']
            if (not isinstance(prefix,str) or len(prefix)>200 or not re.fullmatch(r'[\w()（） .,-]+(?:/[\w()（） .,-]+){0,5}',prefix)
                    or any(part!=part.strip(' .') for part in prefix.split('/'))):
                raise web.HTTPBadRequest()
        if name=='ImageResizeKJv2' and fields.get('device','cpu')!='cpu':
            raise web.HTTPBadRequest()
        if name=='VHS_VideoCombine':
            if (fields.get('format') not in ('video/h264-mp4','image/gif','image/webp') or fields.keys()-{
                    'images','frame_rate','loop_count','filename_prefix','format','pingpong','save_output','audio',
                    'pix_fmt','crf','save_metadata','trim_to_audio','dither','lossless','quality'}):
                raise web.HTTPBadRequest()
        if name=='Load Image Batch':
            folder,pattern = fields.get('folder'),fields.get('pattern','*')
            if not isinstance(folder,str) or not isinstance(pattern,str) or not re.fullmatch(r'[\w*?. -]{1,80}',pattern) or '**' in pattern:
                raise web.HTTPBadRequest()
            if folder!='input':
                rel = folder.removesuffix(' [input]')
                if (not re.fullmatch(r'[\w -]+(?:/[\w -]+){0,4}',rel)
                    or not (directory/rel).resolve().is_relative_to(directory.resolve()) or not (directory/rel).is_dir()):
                    raise web.HTTPBadRequest()
                fields['folder']=rel+' [input]'
        if name=='SimpleCalculatorKJ':
            expr = fields.get('expression')
            if not isinstance(expr,str) or not re.fullmatch(r'[a-k0-9 ()+*./%-]{1,128}',expr) or '**' in expr:
                raise web.HTTPBadRequest()


@web.middleware
async def business(request, handler):
    import folder_paths
    path = request.path
    if path in ('/object_info','/api/object_info'):
        if request.method != 'GET':
            raise web.HTTPForbidden()
        response = await handler(request)
        return web.json_response(sanitize(json.loads(response.body)))
    if path.startswith(('/api/object_info/','/object_info/')):
        raise web.HTTPForbidden()
    if request.method=='POST' and path in ('/prompt','/api/prompt','/api/media-input/preflight'):
        body=await request.json()
        if not isinstance(body,dict):
            raise web.HTTPBadRequest()
        check_prompt(body.get('prompt'),Path(folder_paths.get_input_directory()))
        request._read_bytes=json.dumps(body,ensure_ascii=False).encode()
    return await handler(request)
