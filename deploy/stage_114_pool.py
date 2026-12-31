"""Upload only committed, explicitly listed 114 modules. No configuration or user data."""
import argparse
import ast
import hashlib
import tempfile
import base64
import io
import json
from pathlib import Path
import re
import runpy
import subprocess
import tarfile
import sys
import zlib

ROOT = Path(__file__).resolve().parents[1]
FILES = [f'deploy/{n}.py' for n in ('business_nodes canvas_114 canvas_events canvas_media canvas_workspace native_media '
         'pool_home pool_media pool_worker pool_calls pool_checkpoint provider_client provider_faults provider_fields provider_methods '
         'provider_video provider_wire provider_worker pool_dispatch install_114_pool handover_114_pool rolling_114 roll_114 runtime_114').split()]
FILES += ['utils/checkpoint.py','utils/executor_compat.py','utils/scheduler_store.py', 'monitor/pool_gateway.py', 'monitor/staff_114.py', 'monitor/source.py']

# Shared-service artifacts are staged with the portal, never installed by rolling-update.
PANEL = ['monitor/'+name+'.py' for name in ('api','local_policy','pool_panel','policy_service',
         'gateway_uploads','upload_metrics','upload_storage','connection_storage','canvas_accounts',
         'reports')] + ['account-manager-web/administration.'+ext for ext in ('html','css','js')]
PORTAL = PANEL + ['monitor/pool_admission.py','monitor/employee_limits.py','utils/direct_gate.py','monitor/canvas_tracking.py','monitor/canvas_extensions.py','monitor/canvas_media.py','monitor/canvas_114.py','monitor/static/app.js',
          'monitor/static/business/migrate.js']
PROVIDER = ['deploy/provider_'+name+'.py' for name in (
    'client faults fields methods video wire worker native native_check runtime service audit bailian drama extra').split()]
NATIVE = sorted(set(PROVIDER + ['deploy/'+name+'.py' for name in (
    'pool_worker','pool_calls','canvas_media','roll_114','rename_114_videos','recover_114_wan')]))
FILES = sorted(set(FILES + PROVIDER + ['monitor/provider_evidence.py','utils/api_audit.py']))
BINARY = ('.wasm','.tflite')

REMOTE = r'''
import os, json, base64, zlib, subprocess as sp, sys, re
from pathlib import Path
os.umask(0o022)
root = Path('/opt/am114-pool/releases')/revision
for folder in (root.parent.parent, root.parent, root):
    folder.mkdir(exist_ok=True)
    if folder.resolve()!=folder or folder.stat().st_uid or folder.stat().st_mode & 0o022:
        raise RuntimeError('Untrusted release path')
for name,data in json.loads(zlib.decompress(base64.b64decode(bundle))).items():
    if not (re.fullmatch('(deploy|monitor|utils)/[a-z0-9_]+[.]py',name)
            or name in ('account-manager-web/administration.html','account-manager-web/administration.css','account-manager-web/administration.js')
            or name in ('monitor/static/app.js','monitor/static/business/migrate.js')
            or re.fullmatch('web/((video/(vision/)?)|js/)[A-Za-z0-9_-]+[.](mjs|js|wasm|txt|tflite)',name)):
        raise ValueError('Unexpected release member')
    path=root/name
    path.parent.mkdir(exist_ok=True, parents=True)
    if path.resolve()!=path:
        raise ValueError('Invalid release path')
    raw=base64.b64decode(data,validate=True) if name.endswith(('.wasm','.tflite')) else data.encode()
    if name.endswith('.py'):
        compile(raw,name,'exec')
    elif name.endswith('.wasm') and not raw.startswith(b'\x00asm'):
        raise ValueError('Invalid WASM binary')
    if path.exists():
        if path.read_bytes()!=raw:
            raise RuntimeError('Release is immutable')
    else:
        with path.open('xb') as f:
            f.write(raw)
print('release',revision,flush=True)
if action == 'stage-native':
    # Staging is immutable. No live writes or service restarts here.
    sys.exit(0)
if action == 'rolling-update':
    sys.path.insert(0,str(root/'deploy'))
    import rolling_114, install_114_pool
    rolling_114.run(install_114_pool,root,plan)
    sys.exit(0)
if action == 'check-update':
    # Management code and the tested application revision advance independently.
    print('installer',installer_rev,flush=True)
    sys.exit(sp.run(['/usr/bin/python3','-I','-B','-',str(root),action],input=installer.encode()).returncode)
if action != 'stage':
    sys.exit(sp.call(['/usr/bin/python3','-I','-B',str(root/'deploy/install_114_pool.py'),action]))
'''


def require_main(rev):
    remote = subprocess.check_output(['git','ls-remote','--exit-code','origin','refs/heads/main'],
                                     cwd=ROOT,text=True).split()
    if remote != [rev,'refs/heads/main']:
        raise ValueError('Stage only the tested commit at the current origin/main tip')


def worker_manifest(src):
    tree = ast.parse(src['deploy/install_114_pool.py'])
    modules, = [ast.literal_eval(n.value.func.value).split() for n in tree.body
                if isinstance(n,ast.Assign) and ast.unparse(n.targets[0])=='MODULES']
    data = {name+'.py':src['deploy/'+name+'.py'] for name in modules}
    data['am_pool/__init__.py'] = ''
    for name in ('executor_compat.py','checkpoint.py'):
        data['am_pool/'+name] = src['utils/'+name]
    for name,source in data.items():
        for node in ast.walk(ast.parse(source)):
            imports = []
            if isinstance(node,ast.Import) or isinstance(node,ast.ImportFrom) and not node.module:
                imports = [n.name for n in node.names]
            elif isinstance(node,ast.ImportFrom):
                imports = [node.module]
            for dep in imports:
                if dep.startswith(('pool_','provider_','canvas_','business_nodes','native_media')) and dep not in modules:
                    raise ValueError('Missing worker import: '+dep)
    return {k:hashlib.sha256(v.encode()).hexdigest() for k,v in data.items()}


def package(rev, web=False, *, native=False):
    files = list(NATIVE if native else FILES)
    if web:
        assets = runpy.run_path(str(ROOT/'monitor/canvas_extensions.py'))['ASSETS']
        files.extend([*PORTAL, *('web/'+name for name in sorted(assets))])
    raw = subprocess.check_output(['git','archive',rev,'--',*files],cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        src = {}
        for name in files:
            data = archive.extractfile(name).read()
            src[name] = base64.b64encode(data).decode() if name.endswith(BINARY) else data.decode().replace('\r\n','\n')
    if not native:
        worker_manifest(src)
    return base64.b64encode(zlib.compress(json.dumps(src,ensure_ascii=False).encode(),3)).decode()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host',help='SSH config alias for the managed 114 server')
    parser.add_argument('action',choices=('stage-native','stage','trial','stop-trial','status','preflight','check-update','rolling-update'))
    parser.add_argument('--rev',default='HEAD')
    parser.add_argument('--comfy',type=Path)
    args=parser.parse_args()
    if args.host.startswith('-') or args.rev.startswith('-'):
        parser.error('Invalid host or revision')
    rev=subprocess.check_output(['git','rev-parse','--verify',args.rev+'^{commit}'],cwd=ROOT,text=True).strip()
    subprocess.run(['git','merge-base','--is-ancestor',rev,'origin/main'],cwd=ROOT,check=True)
    if not re.fullmatch('[0-9a-f]{40}',rev):
        raise ValueError('Invalid revision')
    plan = None
    if args.action=='rolling-update':
        require_main(rev)
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder)/'gate.json'
            cmd = [sys.executable,'-I',str(ROOT/'scripts/compatibility.py'),'release-check','--ref',rev,'--out',str(report)]
            if args.comfy:
                cmd += ['--comfy',str(args.comfy.resolve())]
            subprocess.run(cmd,cwd=ROOT,check=True)
            gate = json.loads(report.read_bytes())
            if gate['passed'] is not True or gate['ref']!=rev:
                raise ValueError('Release blocked')
            plan = gate['plan']
            review = subprocess.check_output(['git','ls-remote','--exit-code','origin','refs/heads/compatibility-114'],
                                             cwd=ROOT,text=True).split()
            if review != [gate['review'],'refs/heads/compatibility-114']:
                raise ValueError('Review changed or stale')
        require_main(rev)
    native = args.action=='stage-native'
    if native:
        require_main(rev)
    bundle = package(rev, web=args.action=='check-update', native=native)
    installer, installer_rev = '', ''
    if args.action=='check-update':
        installer_rev=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
        subprocess.run(['git','merge-base','--is-ancestor',installer_rev,'origin/main'],cwd=ROOT,check=True)
        installer=subprocess.check_output(['git','show',installer_rev+':deploy/update_114_pool.py'],cwd=ROOT).decode()
    if plan:
        source = json.loads(zlib.decompress(base64.b64decode(bundle)))
        if worker_manifest(source)!=plan['worker']:
            raise ValueError('Unreviewed worker manifest')
    code=f'plan={plan!r}\ninstaller={installer!r}\ninstaller_rev={installer_rev!r}\nrevision={rev!r}\naction={args.action!r}\nbundle={bundle!r}\n'+REMOTE
    ssh=['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8',
         '-o','ClearAllForwardings=yes',args.host,'sudo -n /usr/bin/python3 -I -B -']
    subprocess.run(ssh,input=code.encode(),check=True)


if __name__=='__main__':
    main()
