"""Forward native submissions while isolating workspace data and credentials."""
import math
import json
import re

# Only server-owned inputs are reserved. Do not match ordinary fields such as max_tokens.
PRIVATE = re.compile(r'api_?key|authorization|password|secret|credential|cookie|(?:access_|auth_)?token|base_url|callback_url|input_path|endpoint|api_url|private_key|auth_token_comfy_org|api_key_comfy_org|_am_workspace|extra_pnginfo|dynprompt|unique_id|__.*',re.I)
LOAD = {'LoadImageMask':('image','png'), 'LoadAudio':('audio','wav'), 'LoadImage':('image','png'), 'LoadVideo':('file','mp4'), 'VHS_LoadVideo':('video','mp4')}
MEDIA = {'image':'png','video':'mp4','audio':'wav'}


class ProtectedInput(ValueError):
    def __init__(self, node_id, field):
        self.node_id = node_id
        self.field = field
        super().__init__('Protected input')


def require(ok):
    if not ok:
        raise ValueError('Invalid business workflow')


def linked(value):
    return (isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)
            and type(value[1]) is int)


def active_graph(graph, targets):
    # Limit media preflight and transfers to dependencies of the requested outputs.
    # ComfyUI still validates the original graph and selects executable outputs.
    if targets is None:
        return graph
    pending, active = list(targets), {}
    while pending:
        key = pending.pop()
        if key in active or key not in graph:
            continue
        node = active[key] = graph[key]
        if isinstance(node, dict) and isinstance(node.get('inputs'), dict):
            pending.extend(v[0] for v in node['inputs'].values() if linked(v))
    return active


def relative(value):
    require(isinstance(value,str) and '\0' not in value and not value.startswith(('/', '\\'))
            and not re.match(r'^[A-Za-z]:',value) and '..' not in value.replace('\\','/').split('/'))


def metadata(value):
    if isinstance(value,dict):
        return {k:metadata(v) for k,v in value.items() if k not in ('auth','client_id','workspace')
                and (k=='extra_pnginfo' or not PRIVATE.fullmatch(k))}
    if isinstance(value,list):
        return [metadata(v) for v in value]
    return value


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
    data = json.loads(raw)
    require(isinstance(data,dict) and isinstance(data.get('items'),list))
    for row in data['items']:
        require(isinstance(row,dict) and isinstance(row.get('file'),str))
        if row['file']:
            require(isinstance(row.get('kind'),str) and row['kind'] in MEDIA and '/' not in row['file'])
            upload(row['file'],MEDIA[row['kind']])
    return raw


def clean_fields(name,fields,graph=None,parents=None,*,node_id=''):
    # The gateway owns credentials and filesystem isolation. ComfyUI owns input semantics.
    result={}
    for key,value in fields.items():
        if PRIVATE.fullmatch(key):
            if value not in ('',None,'{}'):
                raise ProtectedInput(node_id,key)
            continue
        if value is not None and not linked(value):
            try:
                if key in ('filename_prefix','output_base_name') or (value and isinstance(value,str) and
                        (key in ('file','path','directory','root','filename') or key.endswith(('_path','_dir')))):
                    relative(value)
                if key=='folder':
                    require(isinstance(value,str) and not value.endswith((' [output]',' [temp]')))
                    relative(value.removesuffix(' [input]'))
                if key in ('audio_file','voice_file','video_file','local_video') or (
                        name in ('ComfyUI-LLM Concat Video Files','ComfyUI-LLM Timestamp Concat') and key in ('video_1','video_2')):
                    require(value=='' or isinstance(value,list))
            except ValueError:
                raise ProtectedInput(node_id,key) from None
        result[key]=value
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
        if not linked(value) and not valid_upload(value,ext):
            raise MediaError(node_id,field,missing=not value)
    elif name=='MediaInput.Files' and 'manifest' in fields:
        raw=fields.get('manifest')
        if not raw:
            raise MediaError(node_id,'manifest',True)
        try:
            fields=dict(fields,manifest=manifest(raw))
        except (ValueError,TypeError,RecursionError,KeyError):
            raise MediaError(node_id,'manifest') from None
    return fields


def clean_prompt(body):
    require(isinstance(body,dict))
    graph=body.get('prompt')
    require(isinstance(graph,dict))
    result={'prompt':{}}
    targets=body.get('partial_execution_targets')
    if 'partial_execution_targets' in body:
        require(targets is None or isinstance(targets,list) and all(isinstance(k,str) for k in targets))
        result['partial_execution_targets']=targets
    active=active_graph(graph,targets)
    if 'number' in body:
        require(math.isfinite(float(body['number'])))
        result['number']=body['number']
    if 'front' in body:
        result['front']=body['front']
    for field in ('extra_data','workflow_metadata'):
        if field in body:
            require(isinstance(body[field],dict))
            result[field]=metadata(body[field])
    if 'client_id' in body:
        client=body['client_id']
        require(isinstance(client,str) and re.fullmatch('[a-zA-Z0-9_-]{0,128}',client))
        result['client_id']=client
    for key,node in graph.items():
        require(isinstance(node,dict) and isinstance(node.get('class_type'),str) and isinstance(node.get('inputs'),dict))
        name=node['class_type']
        fields=check_media(key,name,node['inputs']) if key in active else node['inputs']
        result['prompt'][key]=dict(class_type=name,inputs=clean_fields(name,fields,node_id=key))
        if isinstance(node.get('_meta'),dict):
            result['prompt'][key]['_meta']=metadata(node['_meta'])
    return result
