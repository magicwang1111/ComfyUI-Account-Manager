"""Browser-to-worker boundary. Rebuild the API graph, never relay browser metadata."""
import json
import math
import re

ID = re.compile(r'[a-zA-Z0-9_-]{1,64}(?::[a-zA-Z0-9_-]{1,64}){0,12}')
UNSAFE = re.compile(r'(?:[a-z][a-z0-9+.-]*://|(?:^|\s)(?:file:|data:|/[^ /]|\\\\)|[a-z]:[\\/]|(?:^|[/\\])\.\.([/\\]|$)|'
                    r'-----BEGIN [A-Z ]*PRIVATE KEY|\bBearer\s+\S+|\bsk-[a-z0-9_-]{16,}|\x00|[\ud800-\udfff])', re.I)
PRIVATE = re.compile(r'api_?key|authorization|password|secret|credential|cookie|token$|base_url|callback_url|'
                     r'input_path|extra_payload_json|model_override|extra_pnginfo|dynprompt|^unique_id$|^__',re.I)
LOAD = {'LoadAudio':('audio','wav'), 'LoadImage':('image','png'), 'LoadVideo':('file','mp4'), 'VHS_LoadVideo':('video','mp4')}
MEDIA = {'image':'png','video':'mp4','audio':'wav'}
BOUNDS = {'width':(0,4096),'height':(0,4096),'custom_width':(0,2048),'custom_height':(0,2048),
          'batch_size':(1,8),'inputcount':(1,32),'frame_load_cap':(0,480),'loop_count':(0,8),
          'parallel_requests':(1,4),'max_agent_turns':(1,50),'max_images':(1,16),'layer_count':(1,32),
          'n':(1,16),'crf':(0,51),'x':(0,16384),'y':(0,16384)}


def require(ok):
    if not ok:
        raise ValueError('Invalid business workflow')


def safe_text(value):
    require(isinstance(value,str) and len(value)<=65536 and not UNSAFE.search(value))


def relative(value):
    require(isinstance(value,str) and len(value)<=300 and re.fullmatch(r'[\w()（） .,-]+(?:/[\w()（） .,-]+){0,5}',value))
    require(all(part==part.strip(' .') for part in value.split('/')))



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


def upload(value,ext):
    require(valid_upload(value,ext))


def manifest(raw):
    safe_text(raw)
    try:
        data=json.loads(raw)
    except RecursionError:
        raise ValueError('Invalid manifest') from None
    require(isinstance(data,dict) and data.get('version')==1 and isinstance(data.get('items'),list) and len(data['items'])<=100)
    items=[]
    for row in data['items']:
        require(isinstance(row,dict) and isinstance(row.get('file'),str))
        if not row['file']:
            continue
        require(isinstance(row.get('kind'),str) and row['kind'] in MEDIA and '/' not in row['file'])
        upload(row['file'],MEDIA[row['kind']])
        item={key:row[key] for key in ('kind','file','label','role','stage') if key in row}
        for value in item.values():
            safe_text(value)
        items.append(item)
    opts=data.get('settings',{})
    require(isinstance(opts,dict))
    settings={}
    for key, maximum in {'max_edge':4096,'max_pixels':16777216,'max_mb':256,'quality':100,'video_edge':4096,'audio_rate':192000}.items():
        if key in opts:
            require(type(opts[key]) is int and 0<=opts[key]<=maximum)
            settings[key]=opts[key]
    for key in ('mode','format','target','cache','pad','mp4'):
        if key in opts:
            if key in ('cache','pad','mp4'):
                require(type(opts[key]) is bool)
            else:
                safe_text(opts[key])
            settings[key]=opts[key]
    return json.dumps(dict(version=1,items=items,settings=settings),ensure_ascii=False)


def clean_fields(name,fields,graph,parents):
    # Enforce media ownership and resource limits, leaving ports and types to ComfyUI.
    require(isinstance(fields,dict) and len(fields)<=128)
    result={}
    for key,value in fields.items():
        require(isinstance(key,str) and 1<=len(key)<=160 and '\0' not in key)
        if PRIVATE.search(key):
            require(value in ('',None,'{}'))
            continue
        if value is None or (key=='preview' and name=='ResolutionSelector'):
            continue
        link=isinstance(value,list)
        if link:
            require(len(value)==2 and isinstance(value[0],str) and value[0] in graph and type(value[1]) is int and 0<=value[1]<=127)
            parents.add(value[0])
            value=list(value)
        else:
            if isinstance(value,str):
                if name=='ComfyUI-LLM Gemini 4 Agent' and key=='prompt':
                    # One public video page only. The isolated Gemini adapter sends a
                    # structured page ID to its vendor, never a caller-controlled host.
                    scrubbed = re.sub(r'(?<!\S)https://www\.tiktok\.com/@[A-Za-z0-9_.]{1,32}/video/[0-9]{10,24}(?=\s|$)',
                                      '[TikTok]',value,count=1)
                    require(len(value)<=65536)
                    safe_text(scrubbed)
                else:
                    safe_text(value)
            else:
                require(type(value) in (bool,int,float) and -(1<<63)<=value<(1<<64) and math.isfinite(value))
        if key in BOUNDS:
            lo,hi=BOUNDS[key]
            require(type(value) is int and lo<=value<=hi)
        if key in ('frame_rate','force_rate','megapixels'):
            require(type(value) in (float,int) and 0<=value<=(16 if key=='megapixels' else 120))
        if key=='output_dir' and value:
            relative(value)
        if key=='filename_prefix' or key=='output_base_name':
            relative(value)
            require(len(value)<=200)
        if key=='folder':
            require(isinstance(value,str))
            relative(value.removesuffix(' [input]'))
        if key=='pattern':
            require(isinstance(value,str) and re.fullmatch(r'[\w*?. -]{1,80}',value) and '**' not in value)
        if key=='filename_text_extension':
            require(type(value) is bool)
        if key=='protocol':
            require(value in ('openai','dashscope'))
        if key=='reference_video' and name.startswith('Comfyui-Kling-Wrapper '):
            require(value=='' or link)
        if key=='expression':
            require(isinstance(value,str) and re.fullmatch(r'[a-k0-9 ()+*./%-]{1,128}',value) and '**' not in value)
        if key in ('audio_file','voice_file','video_file','local_video') or (name in ('ComfyUI-LLM Concat Video Files','ComfyUI-LLM Timestamp Concat') and key in ('video_1','video_2')):
            require(value=='' or link)
        if re.search(r'_(?:urls?|uri)(?:_\d+)?$',key) and value!='':
            require(link)
        if key in ('skill','skill_override','prompt_name'):
            require(isinstance(value,str) and not re.search(r'[/\\:]|\.\.',value))
        if key=='console':
            value=False
        result[key]=value
    if name=='ImageResizeKJv2':
        require(result.get('device','cpu')=='cpu')
    if name=='VHS_VideoCombine':
        require(result.get('format') in ('video/h264-mp4','image/gif','image/webp'))
        require(result.get('pix_fmt','yuv420p') in ('yuv420p','yuv420p10le'))
        require('vae' not in result and 'meta_batch' not in result)
    if name=='VHS_LoadVideo':
        w,h=result.get('custom_width') or 1920,result.get('custom_height') or 1080
        maximum=max(1,min(480,36000000//(w*h)))
        result['frame_load_cap']=min(result.get('frame_load_cap') or maximum,maximum)
    return result


class MediaError(ValueError):
    def __init__(self,node_id,field,missing=False):
        self.node_id=node_id
        self.field=field
        self.missing=missing
        super().__init__('Missing or invalid media')


def check_media(node_id,name,fields):
    if name in LOAD:
        field,ext=LOAD[name]
        value=fields.get(field)
        if not valid_upload(value,ext):
            raise MediaError(node_id,field,missing=not value)
    elif name=='MediaInput.Files' and 'manifest' in fields:
        raw=fields.get('manifest')
        if not raw:
            raise MediaError(node_id,'manifest',True)
        try:
            fields=dict(fields,manifest=manifest(raw))
        except (ValueError,TypeError,RecursionError):
            raise MediaError(node_id,'manifest') from None
    return fields


def clean_prompt(body):
    require(isinstance(body,dict))
    graph=body.get('prompt')
    require(isinstance(graph,dict) and 1<=len(graph)<=256)
    result={'prompt':{}}
    if 'client_id' in body:
        client=body['client_id']
        require(isinstance(client,str) and re.fullmatch('[a-zA-Z0-9_-]{1,128}',client))
        result['client_id']=client
    for key,node in graph.items():
        require(isinstance(key,str) and len(key)<=160 and ID.fullmatch(key) and isinstance(node,dict))
        name=node.get('class_type')
        require(isinstance(name,str) and 1<=len(name)<=256 and not UNSAFE.search(name))
    parents={}
    pixels=0
    for key,node in graph.items():
        name=node['class_type']
        parents[key]=set()
        raw=node.get('inputs')
        require(isinstance(raw,dict))
        fields=clean_fields(name,check_media(key,name,raw),graph,parents[key])
        if name in ('EmptyImage','ImageScale','ImageCrop','ImageResizeKJv2'):
            w,h=fields.get('width'),fields.get('height')
            require(w is not None and h is not None and (w and h or name in ('ImageScale','ImageResizeKJv2') and (w or h)))
            area=(w or h)*(h or w)*fields.get('batch_size',1)
            require(area<=16777216)
            pixels+=area
        result['prompt'][key]=dict(class_type=name,inputs=fields)
    require(pixels<=33554432 and len(json.dumps(result,ensure_ascii=False).encode())<=2<<20)
    while parents:
        ready={k for k,deps in parents.items() if not deps}
        require(ready)
        parents={k:deps-ready for k,deps in parents.items() if k not in ready}
    return result
