"""Native extensions in one-use 114 provider processes. Only projected values leave the jail."""
import asyncio
import importlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import sys
import tempfile
from types import ModuleType

import provider_client as rpc
import provider_runtime as rt
import provider_video as video
from provider_wire import require, video_type, text, check_audio


def load(key, credential, work):
    from comfy.cli_args import args
    args.cpu = True
    import folder_paths
    for kind in ('temp', 'output', 'input'):
        getattr(folder_paths, 'set_'+kind+'_directory')(str(work))
    plugin = rpc.EXTENSIONS[key]
    package = rt.PACKAGE
    def module(path):
        return importlib.import_module(package+'.'+path)
    if plugin in (*rt.VIDEO, rt.GPT, rt.BANANA):
        native = rt.setup(plugin, credential, set())
    else:
        pkg = ModuleType(package)
        pkg.__path__ = [str(rt.SOURCE/'py' if key in ('horse','subtitle') else rt.SOURCE)]
        sys.modules[package] = pkg
        native = None if key in ('las','mps','mediakit') else module('nodes')
    if key == 'horse':
        native.CONFIG_JSON_PATH = credential
        native._env_value = native._legacy_value = lambda *a: ''
        native._upload_file = native._upload_file_to_oss
    if key == 'speech':
        native.load_api_key = lambda: module('config').load_api_key(credential)
        native.CACHE_PATH = work/'voices.json'
    if key == 'prep':
        module('video_preprocess.settings').CONFIG_PATH = credential
    if key == 'subtitle':
        module('api.config').CONFIG_JSON_PATH = credential
    if key == 'minih':
        native.load_config = lambda: module('client').load_config(credential)
    if key == 'qimage':
        module('api').CONFIG_PATH = credential
    registry = {}
    for name, (channel, target, _) in rpc.HANDLERS.items():
        if key != channel:
            continue
        path, _, cls = target.rpartition('.')
        source = module(path) if path else native
        if key in ('las','mps','mediakit'):
            source.LOCAL_CONFIG_PATH = credential
            source._archive_reference = lambda *a: None
        registry[name] = getattr(source, cls)
    return registry


def setup(key, work):
    cred, _ = rt.inputs(rpc.EXTENSIONS[key], os.environ['CREDENTIALS_DIRECTORY'], work,
                        allowed=rpc.EXTENSIONS.values())
    logging.disable(logging.CRITICAL)
    tempfile.tempdir = str(work)
    os.environ.update(TMPDIR=str(work), HOME=str(work))
    return load(key, cred, work)


def owned(assets, value, kind='ticket'):
    require(type(value) is str and re.fullmatch('am114-'+kind+'-[0-9a-f]{64}', value))
    return assets.resolve(kind, value)


def check_value(value, spec, work):
    kind = spec[0]
    if isinstance(kind,(list,tuple)):
        require(value in kind)
    elif kind == 'COMBO':
        require(value in spec[1]['options'])
    elif kind == 'STRING':
        require(isinstance(value,str) and '\x00' not in value)
    elif kind in ('INT','FLOAT'):
        require(type(value) in ((int,) if kind=='INT' else (float,int)))
        opts = spec[1] if len(spec)>1 else {}
        require(opts.get('min',-2**64) <= value <= opts.get('max',2**64))
    elif kind == 'BOOLEAN':
        require(type(value) is bool)
    elif kind == 'IMAGE':
        rpc.methods.image(value)
    elif kind == 'VIDEO':
        require(type(value) is video_type() and Path(value.get_stream_source()).parent == work)
    elif kind == 'AUDIO':
        require(type(value) is dict and set(value) == {'waveform','sample_rate'})
        check_audio(value)
    else:
        require(kind.startswith('COMFYUI_KLING_WRAPPER_'))
        safe_structure(value)


def safe_structure(v):
    if type(v) is str:
        text(v,field='url')
    elif type(v) is dict:
        for k,x in v.items():
            require(not re.search(r'url|file|path|uri|callback',k,re.I) or not x)
            safe_structure(x)
    elif type(v) in (list,tuple):
        for x in v:
            safe_structure(x)
    elif v is not None and type(v) not in (bool,int,float):
        rpc.methods.image(v)


def prepare(name, cls, params, work, assets):
    key = rpc.route(name)
    require(type(params) is dict)
    schema = cls.GET_NODE_INFO_V1()['input'] if key == 'qimage' else cls.INPUT_TYPES()
    fields = {**schema.get('optional',{}), **schema['required']}
    values = dict(params)
    if key in ('subtitle','las','mps','mediakit'):
        media = values.pop('media', None)
        require(not values.get('video_url') and not values.get('local_video') and not values.get('video_file'))
        remote = values.pop('remote_source', '')
        if remote:
            require(media is None and len(remote) <= 8192)
            media = video_type()(asyncio.run(video.download_result(remote,work,None)))
        if media is not None:
            check_value(media, ('VIDEO',), work)
            values['local_video'] = Path(media.get_stream_source()).name
        else:
            require(key=='mps' and values.get('resume_task_id'))
        if key!='subtitle':
            values['video_url'] = ''
    upload = None
    if key == 'kvideo' and 'media' in values:
        media = values.pop('media')
        check_value(media, ('VIDEO',), work)
        if 'reference_video_input' in fields:
            values['reference_video_input'] = media
        elif 'video_input' in fields:
            values['video_input'] = media
        else:
            upload = 'base_video_url' if 'base_video_url' in fields else 'video_url'
            require(upload in fields and not values.get(upload))
    if key == 'horse' and name.endswith('Video Edit'):
        media = values.pop('media')
        check_value(media, ('VIDEO',), work)
        require(not values.get('video_url'))
    require(values.keys() <= fields.keys())
    for k,v in list(values.items()):
        if k=='local_video':
            continue
        if k=='content' and key=='minih':
            if type(v) is str:
                values[k] = json.loads(owned(assets,v,'content'))
            else:
                builder = sys.modules[rt.PACKAGE+'.nodes'].MiniMaxH3ContentBuilder
                allowed = builder.INPUT_TYPES()
                ports = {**allowed['required'], **allowed['optional']}
                require(type(v) is dict and v.keys() <= ports.keys())
                for port,item in v.items():
                    check_value(item,ports[port],work)
                values[k] = builder().build(**v)[0]
            continue
        if k=='reference_images' and key=='qimage':
            require(type(v) is dict and len(v)<=10)
            for slot,item in v.items():
                require(re.fullmatch('image[0-9]',slot))
                rpc.methods.image(item)
            continue
        if (key == 'speech' and k == 'voice_id') or (key == 'ark' and k == 'custom_speaker_id'):
            if name in ('MiniMaxVoiceClone', 'ComfyUI-Seedance Voice Clone V3 Train'):
                # Never look up another user's existing voice by a caller-selected ID.
                import hashlib
                audio = values.get('reference_audio', values.get('audio'))
                check_value(audio, ('AUDIO',), work)
                h = hashlib.sha256(str(audio['sample_rate']).encode())
                h.update(audio['waveform'].contiguous().numpy().tobytes())
                h.update(v.encode())
                values[k] = 'am114v'+h.hexdigest()[:24]
            elif not (key=='speech' and v and v in os.environ.get('AM114_TTS_VOICES','').split(',')):
                values[k] = owned(assets, v, 'voice')
            continue
        if k == 'element_list' and v:
            require(isinstance(v,list) and len(v) <= 16)
            values[k] = [{'element_id':owned(assets,item['element_id'])} for item in v]
            continue
        if k == 'ims_region' and v:
            require(v == sys.modules[rt.PACKAGE+'.video_preprocess.settings'].load().get(k))
        if k in ('project_name','group_type'):
            require(v in ('ailookora','AIGC',fields[k][1].get('default')))
        if k in ('group_id','asset_id') or re.search(r'asset_uri(_[0-9]+)?$', k):
            if v:
                values[k] = owned(assets,v,'group' if k=='group_id' else 'ticket' if k=='asset_id' else 'asset')
            continue
        if k in ('generation_request_json','task_id','identifier','element_id','draft_id','task_id_or_external_task_id',
                 'draft_task_id','video_id','audio_id','resume_task_id','external_task_id') and v:
            values[k] = owned(assets,v,'request' if k=='generation_request_json' else 'ticket')
            continue
        if k=='task_ids':
            require(v and len(v.split(','))<=50)
            values[k] = ','.join(owned(assets,x.strip()) for x in v.split(','))
            continue
        if k=='output_base_name':
            require(re.fullmatch(r'[\w .-]{0,96}',v) and '..' not in v)
        if re.search('url|_(file|path|uri)$|api_key|endpoint|callback|model_override|extra_payload|external_task|^vhs_|^imm_project', k):
            require(v in ('',None,'{}'))
        if k=='reference_video' and isinstance(v,str):
            require(not v)
        if k in ('image_list','input','camera_control_config','voice_file') and type(v) is str:
            text(v,field='url')
        check_value(v,fields[k],work)
    if name=='MiniMax H3 List Tasks':
        require(values.get('task_ids'))
    if key=='qimage':
        require(1<=values.get('n',1)<=10 and 1<=values.get('timeout',600)<=1800)
    if key == 'horse' and name.endswith('Video Edit'):
        native = sys.modules[rt.PACKAGE+'.nodes']
        values['video_url'] = native._upload_file(media.get_stream_source(), native._resolve_config())
    if upload:
        native = sys.modules[rt.PACKAGE+'.nodes']
        values[upload] = native._upload_file_to_oss(media.get_stream_source())
    return values


def project(name, result, work, assets):
    if type(result) is dict:
        result = result['result']
    # V3 Kling nodes use EXECUTE_NORMALIZED, which returns io.NodeOutput.
    # Project only its result tuple through the same media and ticket checks.
    if rpc.route(name) == 'kvideo' and not isinstance(result, (tuple, list)):
        from comfy_api.latest import io
        require(isinstance(result, io.NodeOutput))
        result = result.result
    if name.endswith('Kling 4.5 Draft2Video'):
        require(all(len(column)==1 for column in result))
        result = [column[0] for column in result]
    layout = rpc.HANDLERS[name][2]
    require(len(result)==len(layout))
    values = []
    for i,(fmt,v) in enumerate(zip(layout,result)):
        if fmt == '-':
            v = ''
        elif fmt == 'V' and v:
            v = asyncio.run(video.download_result(v,work,None))
        elif fmt in ('P','S') and v:
            path = Path(v).resolve(strict=True)
            require(path.is_relative_to(work) and path.is_file())
            if fmt=='S':
                require(path.suffix in ('.ass','.vtt','.srt') and path.stat().st_size < 1<<20)
                v = (path.suffix,path.read_text('utf-8-sig'))
            else:
                v = str(path)
        elif fmt in 'agt' and v:
            v = assets.issue({'a':'asset','g':'group','t':'ticket'}[fmt],str(v))
        elif fmt == 'C':
            v = assets.issue('content',json.dumps(v))
        elif fmt == 's' and rpc.route(name)=='prep' and i==len(layout)-1:
            report = json.loads(v)
            v = json.dumps({k:report[k] for k in ('backend','status','elapsed_s','output_checked','size_mb','faces_detected')
                            if k in report and isinstance(report[k],(bool,int,float,str)) and '://' not in str(report[k])})
        elif fmt == 's':
            require(type(v) is str and '://' not in v)
            text(v)
        elif fmt == 'E':
            require(isinstance(v,dict) and result[1])
            v = {'element_id':assets.issue('ticket', str(result[1]))}
        elif fmt == 'B' and v:
            import requests
            video.result_host(v,None)
            with requests.get(v,stream=True,timeout=60,allow_redirects=False) as r:
                require(r.status_code==200)
                data = r.raw.read(32<<20)
                require(not r.raw.read(1) and data.startswith((b'ID3',b'\xff',b'RIFF')))
                v = ('.wav' if data.startswith(b'RIFF') else '.mp3',
                     [data[j:j+524288].hex() for j in range(0,len(data),524288)])
        elif fmt == 'n':
            require(type(v) in (bool,int,float))
        values.append(v)
    if name in ('MiniMaxVoiceClone','ComfyUI-Seedance Voice Clone V3 Train','ComfyUI-Seedance Voice Clone V3 Query'):
        values[0] = assets.issue('voice',values[0])
    if name.endswith('Generate Video') and name.startswith('MiniMax H3'):
        values[4] = assets.issue('request',result[4])
    if name.endswith('Kling 4.5 Draft2Video'):
        return tuple([v] for v in values)
    return tuple(values)


def invoke(name, plugin, work, assets):
    key = rpc.route(name)
    require(rpc.EXTENSIONS[key]==plugin)
    cls = setup(key, work)[name]
    params = rpc.wire.load(sys.stdin.buffer,media_dir=work)
    kwargs = prepare(name,cls,params,work,assets)
    method = cls.execute if key=='qimage' else getattr(cls(),cls.FUNCTION)
    inspect.signature(method).bind(**kwargs)
    if os.getenv('AM114_ACCEPTANCE')=='1' and key in ('mps','las','mediakit','subtitle'):
        # Exercise the actual local-media handoff without submitting to a cloud account.
        source = work/kwargs['local_video']
        require(source.parent == work and source.is_file() and source.stat().st_size > 64)
        return project(name,(str(source),'','','','FINISH','') if key=='subtitle' else
                       (str(source),'','synthetic'),work,assets)
    out = method(**kwargs)
    if inspect.isawaitable(out):
        out = asyncio.run(out)
    if key=='qimage':
        out = out.result
    if name=='MiniMax H3 List Tasks':
        allowed = set(kwargs['task_ids'].split(','))
        rows = [{'status':str(v.get('status',''))[:40], 'task_id':assets.issue('ticket',v['task_id'])}
                for v in json.loads(out[0]) if v.get('task_id') in allowed]
        out = json.dumps(rows),len(rows)
    return project(name,out,work,assets)
