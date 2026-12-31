import argparse
import json
import re
import sqlite3
import sys

from . import APIError, ComfyClient, Job, __version__, inspect_workflow
from .batch import batch


class Parser(argparse.ArgumentParser):
    def error(self,message):
        raise APIError('invalid_arguments',message='命令或参数有误，请查看 --help。')


def parse(args):
    p=Parser(prog='comfy-am',description='公司 ComfyUI 客户端，所有业务命令支持 --json')
    p.add_argument('--json',action='store_true')
    p.add_argument('--version',action='version',version=__version__)
    commands=p.add_subparsers(dest='command',required=True)
    check=commands.add_parser('device-check',help='Mac Python 版验证登记证书，不领取密钥')
    check.add_argument('--asset',required=True)
    check.add_argument('--sha256',required=True)
    for name in ['status','whoami','activate','capabilities','doctor','uploads']:
        commands.add_parser(name)
    for name in ['upload','submit','download','batch']:
        cmd=commands.add_parser(name)
        cmd.add_argument('file' if name!='download' else 'pid')
        if name=='upload':
            cmd.add_argument('--mask-for',help='对应工作区 input 原图引用')
        if name=='submit':
            cmd.add_argument('--request-id')
        if name in ('download','batch'):
            cmd.add_argument('--output',required=True)
        if name=='batch':
            cmd.add_argument('--folder',required=True)
            cmd.add_argument('--node',required=True)
            cmd.add_argument('--max-inflight',type=int,default=1)
            cmd.add_argument('--resume',action='store_true')
    for group,actions in [('nodes','list search info'),('workflow','inspect validate'),
                          ('jobs','list get wait outputs cancel recover pending history')]:
        sub=commands.add_parser(group).add_subparsers(dest='action',required=True)
        for name in actions.split():
            cmd=sub.add_parser(name)
            if name not in ('list','pending'):
                cmd.add_argument('value',nargs='+' if name in ('info','get') else None)
    return p.parse_args(args)


def run(a,c):
    name=a.command
    if name=='workflow' and a.action=='inspect':
        return inspect_workflow(a.value)
    if name=='device-check':
        from .mac_keychain import device_check
        return device_check(a.asset,a.sha256)
    if name=='activate':
        return c.call('ACTIVATE','/am/api/me')
    if name in ('status','whoami'):
        return c.me()
    if name in ('capabilities','doctor','uploads'):
        return getattr(c,name)()
    if name=='upload':
        return c.upload_mask(a.file,dict(name=a.mask_for)) if a.mask_for else c.upload(a.file)
    if name=='nodes':
        if a.action=='info':
            return c.get_nodes(a.value)
        return c.list_nodes() if a.action=='list' else c.search_nodes(a.value)
    if name=='workflow':
        return c.validate(c.load_workflow(a.value))
    if name=='batch':
        return batch(c,c.load_workflow(a.file),a.folder,a.output,a.node,maximum=a.max_inflight,resume=a.resume)
    if name=='download':
        return Job(c,a.pid).download_all(a.output)
    if name=='jobs':
        if a.action=='list':
            return c.jobs()
        if a.action=='pending':
            return c.pending()
        if a.action=='get':
            return c.job(a.value[0]) if len(a.value)==1 else c.statuses(a.value)
        if a.action=='history':
            return c.history(a.value)
        if a.action=='recover':
            job=c.recover(a.value)
        else:
            job=Job(c,a.value)
            if a.action=='wait':
                return job.wait().status()
            return getattr(job,a.action)()
    else:
        job=c.submit(c.load_workflow(a.file),a.request_id)
    return dict(request_id=job.request_id,prompt_id=job.prompt_id,state=job.state)


def main(argv=None, *, factory=None):
    argv=sys.argv[1:] if argv is None else argv
    machine='--json' in argv
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        args=parse([s for s in argv if s!='--json'])
        data=run(args,(factory or ComfyClient.from_local_auth)())
        ok=not (isinstance(data,dict) and data.get('valid') is False)
        if args.command=='batch':
            ok=all(row['state']=='downloaded' for row in data)
        result=dict(ok=ok,data=data)
        code=0 if ok else 3
    except APIError as exc:
        result=dict(ok=False,**exc.data)
        code=4 if 'request_id' in exc.data else 2
    except (ValueError,OSError,KeyError,TypeError,sqlite3.Error,RecursionError):
        result=dict(ok=False,error='invalid_input',message='检查工作流、文件路径、运行目录和本地记录。')
        code=2
    text=json.dumps(result,ensure_ascii=False,indent=None if machine else 2,allow_nan=False)
    print(re.sub(r'am_live_[a-zA-Z0-9_.-]+','[已隐藏]',text))
    return code


if __name__=='__main__':
    sys.exit(main())
