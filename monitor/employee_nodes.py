"""Check published schemas only. Never import or execute plugin validators here."""
import hashlib
import json
import re
from urllib.parse import parse_qsl, urlencode

from .canvas_business import LOAD, PRIVATE

SECRET = re.compile(r'am_live_|bearer\s|BEGIN .*PRIVATE KEY|(?:^|\s)(?:/|[a-z]:[\\/])|://|\bsk-[\w-]{12,}|eyJ[\w-]+\.', re.I)


def public(value):
    if isinstance(value, dict):
        return {k:public(v) for k,v in value.items() if not PRIVATE.fullmatch(k) and not SECRET.search(k)
                and k not in ('traceback','stack','current_inputs','current_outputs','exception_message',
                              'extra_data','client_id','workspace','auth','python_module','base_url')}
    if isinstance(value,list):
        return [public(v) for v in value]
    if isinstance(value,str) and value.startswith(('/view?','/api/view?')):
        try:
            pairs=parse_qsl(value.partition('?')[2],max_num_fields=12)
        except ValueError:
            return ''
        fields={k:v for k,v in pairs if k in ('filename','subfolder','type') and not SECRET.search(v)}
        if fields.get('type') in ('output','temp') and fields.get('filename'):
            return '/api/view?'+urlencode(fields)
    if isinstance(value,str) and SECRET.search(value):
        return ''
    return value


def catalog(info, names=(), brief=False, query=''):
    selected = {name:public(spec) for name,spec in info.items() if not names or name in names}
    if query:
        selected = {k:v for k,v in selected.items() if query.casefold() in
                    ' '.join([k,str(v.get('display_name')),str(v.get('category'))]).casefold()}
    if brief:
        selected = {k:{f:v[f] for f in ('display_name','category','output','output_node') if f in v}
                    for k,v in selected.items()}
    version = hashlib.sha256(json.dumps(selected,sort_keys=True).encode()).hexdigest()
    return selected, version


def validate(body, info):
    graph, targets = body['prompt'], body.get('partial_execution_targets')
    errors, unchecked, edges = [], [], {}
    def fail(node, field, code, message, **extra):
        errors.append(dict(node_id=node,input=field,class_type=types.get(node),code=code,message=message,**extra))
    types = {key:node.get('class_type') for key,node in graph.items() if isinstance(node,dict)
             and isinstance(node.get('class_type'),str)}
    outputs = [k for k,t in types.items() if info.get(t,{}).get('output_node')]
    if targets is not None:
        for key in targets:
            if key not in graph:
                fail(key,None,'missing_target','局部执行目标不存在')
    if not outputs or targets is not None and not set(outputs).intersection(targets):
        fail(None,None,'missing_output','请检查输出节点和局部执行目标')
    pending = list(graph if targets is None else targets)
    while pending:
        key = pending.pop()
        if key in edges or key not in graph:
            continue
        deps = edges[key] = set()
        kind = types.get(key)
        if not kind or kind not in info:
            fail(key,None,'unknown_node','该节点未安装或不可用')
            continue
        fields = graph[key].get('inputs')
        if not isinstance(fields,dict):
            fail(key,None,'missing_inputs','缺少 inputs 对象')
            continue
        schema = info[kind].get('input',{})
        required = schema.get('required',{})
        specs = {**required,**schema.get('optional',{})}
        for name in required.keys()-fields.keys():
            fail(key,name,'missing_input','缺少必填参数')
        for name,value in fields.items():
            spec = specs.get(name)
            if not isinstance(spec,list) or not spec:
                unchecked.append([key,name])
                continue
            expected = spec[0]
            options = spec[1] if len(spec)>1 and isinstance(spec[1],dict) else {}
            if isinstance(value,list) and len(value)==2 and type(value[1]) is int and isinstance(value[0],str):
                src,index = value
                ports = info.get(types.get(src),{}).get('output',[])
                if src not in graph or not 0 <= index < len(ports):
                    fail(key,name,'invalid_link','来源节点或输出序号无效')
                else:
                    deps.add(src)
                    pending.append(src)
                    actual = ports[index]
                    if isinstance(actual,str) and isinstance(expected,str) and '*' not in (actual,expected) and not (
                            set(actual.split(',')) & set(expected.split(','))):
                        fail(key,name,'link_type','连接类型不匹配')
                continue
            choices = expected if isinstance(expected,list) else options.get('options')
            if isinstance(choices,list) and value not in choices:
                if kind in LOAD and LOAD[kind][0]==name:
                    unchecked.append([key,name])  # subfolders are checked by the workspace preflight
                elif all(isinstance(x,(int,float,str,bool)) for x in choices):
                    fail(key,name,'invalid_enum','参数不在可选范围内',allowed_values=choices[:100])
                else:
                    unchecked.append([key,name])
            elif isinstance(expected,str):
                allowed = {'INT':(int,), 'FLOAT':(int,float),'BOOLEAN':(bool,), 'STRING':(str,)}.get(expected)
                if allowed and type(value) not in allowed:
                    fail(key,name,'invalid_type','输入类型不匹配')
                elif type(value) in (int,float) and any(type(options.get(k)) in (int,float) and bad(value,options[k])
                        for k,bad in [('min',lambda a,b:a<b),('max',lambda a,b:a>b)]):
                    fail(key,name,'out_of_range','数值超出允许范围')
                elif not allowed and not choices:
                    unchecked.append([key,name])
    from graphlib import TopologicalSorter, CycleError
    try:
        TopologicalSorter(edges).prepare()
    except CycleError:
        fail(None,None,'cycle','节点连接形成循环')
    return public(dict(valid=not errors, errors=errors, unchecked=unchecked, native_validation='not_run',
                       node_errors={}, stage='static', message='仅检查已公开定义和工作区素材，动态参数及第三方校验须以提交结果为准。'))
