"""Bounded image, visual recognition and text tools for 114's disposable API workers."""
import asyncio
import base64
import io
import json
import re
from importlib import import_module

import httpx

if __package__:
    from . import provider_faults as faults, provider_fields as fields
    from .provider_methods import image
    from .provider_wire import require, text, MAX_TEXT
    from .provider_bailian import host
else:
    import provider_faults as faults, provider_fields as fields
    from provider_methods import image
    from provider_wire import require, text, MAX_TEXT
    from provider_bailian import host

VAPEUR = 'https://api.vapeur.ai'


def post(url, key, body, gemini=False, timeout=600):
    headers = {'x-goog-api-key': key} if gemini else {'Authorization': 'Bearer '+key}
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        with client.stream('POST', url, headers=headers, json=body) as response:
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_bytes(65536):
                data.extend(chunk)
                require(len(data) <= 96 << 20)
    return json.loads(data)


def references(params, name):
    frames = []
    for key in sorted((k for k in params if fields.dynamic(name, k)), key=lambda k:int(k.rsplit('image',1)[1])):
        frames.extend(image(params.pop(key)).split(1))
    if 'images' in params:
        frames.extend(image(params.pop('images')).split(1))
    return frames


def decode_image(source):
    import numpy as np
    import torch
    from PIL import Image, ImageOps
    if source.startswith('https://'):
        raw = bytearray()
        # The installed transport checks HTTPS and forbids redirects.
        with httpx.Client(timeout=90, trust_env=False, follow_redirects=False) as client:
            with client.stream('GET', source) as response:
                require(response.status_code == 200)
                for chunk in response.iter_bytes(65536):
                    raw.extend(chunk)
                    require(len(raw) <= 32 << 20)
    else:
        raw = base64.b64decode(source.partition(',')[2] if source.startswith('data:image/') else source, validate=True)
    with Image.open(io.BytesIO(raw), formats=['JPEG','PNG','WEBP']) as im:
        require(im.width * im.height <= 4096**2 and max(im.size) <= 8192)
        pixels = np.array(ImageOps.exif_transpose(im).convert('RGBA'), dtype=np.float32) / 255
    return torch.from_numpy(pixels[..., :3].copy())[None], torch.from_numpy(1-pixels[..., 3])[None]


def qimage(package, params):
    llm = import_module(package+'.llm')
    config = import_module(package+'.bailian').resolve_bailian_config()
    base = 'https://' + host(config['base_url'])
    model, prompt = params.pop('model'), text(params.pop('prompt'), field='prompt')
    v3 = model.startswith('qwen-image-3.')
    frames = references(params, fields.QIMAGE)
    protocol = params.pop('protocol','openai')
    require(protocol in ('openai','dashscope'))
    timeout = params.pop('timeout',600)
    require(type(timeout) is int and timeout > 0)
    size = params.pop('size','auto').strip().lower()
    require(params.keys() <= {'n','seed','prompt_extend','prompt_extend_mode','enable_thinking','watermark',
                              'negative_prompt','response_format'})
    n = params.get('n',1)
    require(type(n) is int and 1 <= n <= 6)
    seed = params.pop('seed',-1)
    if seed >= 0:
        params['seed'] = seed
    for key in ('prompt_extend','enable_thinking','watermark'):
        require(type(params.get(key,False)) is bool)
    require(params.get('response_format','url') in ('url','b64_json'))
    params.setdefault('response_format', 'b64_json' if v3 else 'url')
    if size and size != 'auto':
        match = re.fullmatch(r'(\d{1,5})\s*[x*]\s*(\d{1,5})',size)
        require(match)
        w,h = map(int,match.groups())
        params['size'] = f'{w}x{h}' if protocol == 'openai' else f'{w}*{h}'
    images = ['data:image/png;base64,'+llm.encode_single_image(frame) for frame in frames]
    require(all(len(s) <= 14_000_000 for s in images))
    if protocol == 'openai':
        path = '/compatible-mode/v1/images/generations'
        body = dict(params, model=model, prompt=prompt)
        if images:
            body['image'] = images
    else:
        path = '/api/v1/services/aigc/multimodal-generation/generation'
        content = [{'image':s} for s in images]+[{'text':prompt}]
        body = dict(model=model, input={'messages':[{'role':'user','content':content}]}, parameters=params)
    data = faults.call('response','Image request failed',post,base+path,config['api_key'],body,timeout=timeout)
    sources = [item.get('b64_json') or item.get('url') for item in data.get('data',[])]
    for choice in (data['output'].get('choices',[]) if isinstance(data.get('output'),dict) else []):
        sources.extend(part['image'] for part in choice['message']['content'] if part.get('image'))
    if not 1 <= len(sources) <= n:
        raise faults.Failure('Missing generated image','response')
    images, masks = zip(*(faults.call('result','Image unavailable',decode_image,s) for s in sources))
    return list(images), list(masks), json.dumps({'image_count':len(images)})


def banana(package, params):
    import torch
    module = import_module(package+'.advanced')
    refs = {key.split('.')[1]:image(params.pop(key)) for key in list(params) if fields.dynamic(fields.ADVANCED,key)}
    require(params.keys() <= set('task prompt resolution aspect_ratio background thinking_level seed strict_mask preserve_input_alpha layer_count search images mask'.split()))
    require(all(type(params.get(k,False)) is bool for k in ('strict_mask','preserve_input_alpha')))
    if 'images' in params:
        image(params['images'])
    if 'mask' in params:
        require(type(params['mask']) is torch.Tensor and params['mask'].ndim in (2,3))
    result = asyncio.run(module.NanoBanana3Advanced().generate(references=refs, **params))['result']
    # Raw vendor payloads and conversation state stay in this disposable process.
    return image(result[0]),result[1],text(result[2]),text(result[3]),'{}',[]


def captions(package, params):
    llm = import_module(package+'.llm')
    frames, model, prompt = params['frames'], params['model'], text(params['prompt'], field='prompt')
    require(frames)
    if model.startswith('gpt-'):
        key = llm.resolve_runtime_config()['api_key']
        url = VAPEUR+'/v1/chat/completions'
    else:
        config = import_module(package+'.bailian').resolve_bailian_config()
        key = config['api_key']
        url = 'https://'+host(config['base_url'])+'/compatible-mode/v1/chat/completions'
    replies = []
    for frame in frames:
        encoded = llm.encode_single_image(image(frame))
        content = [{'type':'image_url','image_url':{'url':'data:image/png;base64,'+encoded}}, {'type':'text','text':prompt}]
        body = {'model':model,'messages':[{'role':'user','content':content}]}
        if model.startswith('qwen4-'):
            body['reasoning_effort'] = 'none'
        elif model.startswith('qwen3') and 'ocr' not in model:
            body['enable_thinking'] = False
        result = post(url,key,body,timeout=180)
        replies.append(text(result['choices'][0]['message']['content']))
    return replies, '', ''


def invoke(package,name,params,root):
    require(type(params) is dict)
    params = dict(params)
    if name == fields.QIMAGE:
        return faults.call('request','Image parameters',qimage,package,params)
    if name == fields.ADVANCED:
        return faults.call('response','Banana generation',banana,package,params)
    if name == fields.CAPTIONS:
        return faults.call('response','Frame analysis',captions,package,params)
    require(name in (fields.SDK, fields.GEMINI))
    return faults.call('response','Agent delivery',agent,package,name,params,root)


async def sdk(model, key, rules, content, search, params):
    from agents import Agent, ModelSettings, OpenAIResponsesModel, RunConfig, Runner, WebSearchTool, set_tracing_disabled
    from openai import AsyncOpenAI
    from openai.types.shared import Reasoning
    set_tracing_disabled(True)
    client = AsyncOpenAI(base_url=VAPEUR+'/v1', api_key=key, max_retries=0,
                         http_client=httpx.AsyncClient(timeout=600,trust_env=False,follow_redirects=False))
    try:
        settings = ModelSettings(store=False, reasoning=Reasoning(effort=params.get('thinking_level','medium')))
        bot = Agent(name='Studio', instructions=rules, model=OpenAIResponsesModel(model,client),
                    model_settings=settings, tools=[WebSearchTool(search_context_size='low')] if search else [])
        run = await Runner.run(bot, input=[dict(role='user',content=content)], max_turns=params.get('max_agent_turns',12),
                               run_config=RunConfig(tracing_disabled=True))
        if search:
            require(any(getattr(i,'type',None)=='web_search_call' and i.status=='completed'
                        for response in run.raw_responses for i in response.output))
        return run.final_output
    finally:
        await client.close()


def agent(package, name, params, root):
    """Text and image analysis only. Never execute model-supplied scripts or local paths."""
    import torch
    llm = import_module(package+'.llm')
    model, prompt = params.pop('agent_model'), text(params.pop('prompt'), field='prompt').strip()
    gemini = name == fields.GEMINI
    frames = references(params, name)
    if __package__:
        from .provider_drama import skill_rules
    else:
        from provider_drama import skill_rules
    require(not params.get('input_path'))
    if params.get('mask') is not None:
        mask = params['mask']
        if mask.ndim == 2:
            mask = mask.unsqueeze(0)
        frames.extend(image(mask.unsqueeze(-1).expand(-1,-1,-1,3)).split(1))
    _, rules = skill_rules(package, params.get('skill_override','auto'), prompt, len(frames))
    require(len(rules.encode()) <= MAX_TEXT)
    key = llm.resolve_runtime_config()['api_key']
    pictures = [llm.encode_single_image(frame) for frame in frames]
    search = bool(re.search(r'联网搜索|联网查询|搜索网页|网页搜索|\bweb search\b|\bsearch the web\b',prompt,re.I))
    if gemini:
        require(re.fullmatch(r'[A-Za-z0-9._-]+', model))
        parts = [{'inlineData':{'mimeType':'image/png','data':s}} for s in pictures]
        parts.append({'text':prompt})
        body = {'systemInstruction':{'parts':[{'text':rules}]},'contents':[{'role':'user','parts':parts}]}
        if search:
            body['tools'] = [{'googleSearch':{}}]
        if 'public_video' in params:
            video = params['public_video']
            require(re.fullmatch(r'[A-Za-z0-9_.]{1,32}/video/[0-9]{10,24}',video))
            parts.append({'text':'Read this public page: https://www.tiktok.com/@'+video})
            body.setdefault('tools',[]).append({'urlContext':{}})
        result = post(VAPEUR+'/gemini/v1beta/models/'+model+':generateContent',key,body,True)
        candidate = result['candidates'][0]
        require(candidate.get('finishReason','STOP') == 'STOP')
        if 'public_video' in params:
            meta = candidate['urlContextMetadata']['urlMetadata']
            require(meta and all(item['urlRetrievalStatus']=='URL_RETRIEVAL_STATUS_SUCCESS' for item in meta))
        if search:
            require(candidate.get('groundingMetadata',{}).get('webSearchQueries'))
        output = '\n'.join(item['text'] for item in candidate['content']['parts'] if 'text' in item and not item.get('thought'))
    else:
        content = [{'type':'input_image','image_url':'data:image/png;base64,'+s} for s in pictures]
        content.append({'type':'input_text','text':prompt})
        output = asyncio.run(sdk(model,key,rules,content,search,params))
    require(output.strip() and len(output.encode()) <= MAX_TEXT and key not in output)
    return torch.zeros((1,1,1,3)), text(re.sub(r'https?://\S+', '[外部链接已省略]',output)), []
