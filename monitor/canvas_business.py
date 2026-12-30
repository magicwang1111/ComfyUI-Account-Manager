"""Forward native submissions while isolating workspace data and credentials."""
import math
import re

# Only server-owned inputs are reserved. Do not match ordinary fields such as max_tokens.
PRIVATE = re.compile(r'api_?key|authorization|password|secret|credential|cookie|access_token|auth_token|private_key|auth_token_comfy_org|api_key_comfy_org|_am_workspace',re.I)
LOAD = {'LoadImageMask':('image','png'), 'LoadAudio':('audio','wav'), 'LoadImage':('image','png'), 'LoadVideo':('file','mp4'), 'VHS_LoadVideo':('video','mp4')}
RESERVED = {'_am_workspace', 'auth_token_comfy_org', 'api_key_comfy_org'}


class ProtectedInput(ValueError):
    def __init__(self, node_id, field):
        self.node_id = node_id
        self.field = field
        super().__init__('Protected input')


def require(ok):
    if not ok:
        raise ValueError('Invalid business workflow')


def metadata(value):
    if isinstance(value,dict):
        return {k:metadata(v) for k,v in value.items() if k not in ('auth','client_id','workspace')
                and not PRIVATE.fullmatch(k)}
    if isinstance(value,list):
        return [metadata(v) for v in value]
    return value


def public_node(key, node):
    # The native validator owns node types, input schemas, links and values.
    if not isinstance(node,dict):
        return node
    result=dict(node)
    fields=node.get('inputs')
    if isinstance(fields,dict):
        for field in RESERVED.intersection(fields):
            raise ProtectedInput(key,field)
        if node.get('class_type')=='QwenImageAPI':
            # This adapter uses the account service's credentials and destination.
            public=dict(fields)
            for field in ('api_key','base_url'):
                if public.pop(field,None) not in ('',None,'{}'):
                    raise ProtectedInput(key,field)
            result['inputs']=public
    if isinstance(node.get('_meta'),dict):
        result['_meta']=metadata(node['_meta'])
    return result


def clean_prompt(body):
    require(isinstance(body,dict))
    graph=body.get('prompt')
    require(isinstance(graph,dict))
    result={'prompt':{}}
    targets=body.get('partial_execution_targets')
    if 'partial_execution_targets' in body:
        require(targets is None or isinstance(targets,list) and all(isinstance(k,str) for k in targets))
        result['partial_execution_targets']=targets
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
    result['prompt']={key:public_node(key,node) for key,node in graph.items()}
    return result
