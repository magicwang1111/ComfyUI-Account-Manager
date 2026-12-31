"""Reproducible local client ZIP and shared-component inventory. No install or network operations."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import subprocess
import zipfile

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ('__main__.py','comfy_am/mac_keychain.py','macos/ComfyAM.swift','macos/build.sh','macos/Info.plist','macos/README.md',
          'install.cmd','register.py','pyproject.toml','README.md','skills/comfy-am/SKILL.md',
          'comfy_am/__init__.py','comfy_am/cli.py','comfy_am/windows.ps1','comfy_am/batch.py')
SHARED = ('monitor/pool_admission.py','monitor/employee_limits.py','monitor/policy_service.py',
          'deploy/114-admission.conf','utils/direct_gate.py','utils/scheduler_store.py',
          'account-manager-web/administration.js','account-manager-web/administration.html','monitor/local_policy.py',
          'deploy/canvas_media.py','monitor/staff_114.py','monitor/pool_gateway.py','monitor/canvas_114.py','monitor/canvas_media.py',
          'monitor/canvas_tracking.py','monitor/gateway_uploads.py','monitor/source.py','monitor/employee_http.py',
          'monitor/employee_jobs.py','monitor/employee_nodes.py','monitor/security/employee.py',
          'monitor/security/__init__.py','monitor/security/api_keys.py','monitor/security/admin.py',
          'monitor/static/security.js','monitor/static/business/employee.js','deploy/pool_dispatch.py')


def git(*args):
    return subprocess.check_output(['git',*args],cwd=ROOT)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def build(rev):
    def read(path):
        return git('cat-file','blob',rev+':'+path)
    data=io.BytesIO()
    files={name:'client/'+name for name in CLIENT}
    files['employee-preview.json']='examples/employee-preview.json'
    with zipfile.ZipFile(data,'w') as archive:
        for name,source in sorted(files.items()):
            raw=read(source)
            if name.endswith('.py'):
                compile(raw,name,'exec')
            if name.endswith('.cmd'):
                raw=raw.replace(b'\r\n',b'\n').replace(b'\n',b'\r\n')
            archive.writestr(zipfile.ZipInfo(name),raw)
        archive.writestr(zipfile.ZipInfo('REVISION'),rev+'\n')
    with zipfile.ZipFile(io.BytesIO(data.getvalue())) as check:
        if check.testzip() or set(check.namelist())!=set(files)|{'REVISION'}:
            raise ValueError('客户端归档校验失败')
    shared={path:digest(read(path)) for path in SHARED}
    shared['client/comfy-am.zip']=digest(data.getvalue())
    return data.getvalue(),dict(ref=rev,shared=shared)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ref',required=True)
    parser.add_argument('--out',required=True,type=Path)
    args=parser.parse_args()
    rev=git('rev-parse','--verify','--end-of-options',args.ref+'^{commit}').decode().strip()
    data,manifest=build(rev)
    if args.out.suffix.lower()!='.zip':
        parser.error('输出文件须为 .zip')
    if args.out.exists():
        if args.out.read_bytes()!=data:
            parser.error('目标已存在且内容不同，请使用新目录。')
    else:
        with args.out.open('xb') as stream:
            stream.write(data)
    print(json.dumps(manifest,sort_keys=True,indent=2))


if __name__=='__main__':
    main()
