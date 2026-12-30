"""Upload only committed, explicitly listed 114 modules. No configuration or user data."""
import argparse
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
         'provider_video provider_wire provider_worker pool_dispatch install_114_pool handover_114_pool').split()]
FILES += ['utils/checkpoint.py','utils/executor_compat.py','utils/scheduler_store.py', 'monitor/pool_gateway.py', 'monitor/staff_114.py', 'monitor/source.py']

PORTAL = ['monitor/canvas_extensions.py','monitor/canvas_media.py','monitor/canvas_114.py','monitor/static/app.js',
          'monitor/static/business/migrate.js']
NATIVE = ['deploy/'+name+'.py' for name in (
    'pool_worker','provider_worker','canvas_media','roll_114','rename_114_videos','recover_114_wan')]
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
if action in ('check-update','update'):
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
    return base64.b64encode(zlib.compress(json.dumps(src,ensure_ascii=False).encode(),3)).decode()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host',help='SSH config alias for the managed 114 server')
    parser.add_argument('action',choices=('stage-native','stage','trial','stop-trial','status','preflight','activate','check-update','update'))
    parser.add_argument('--rev',default='HEAD')
    args=parser.parse_args()
    if args.host.startswith('-') or args.rev.startswith('-'):
        parser.error('Invalid host or revision')
    rev=subprocess.check_output(['git','rev-parse','--verify',args.rev+'^{commit}'],cwd=ROOT,text=True).strip()
    subprocess.run(['git','merge-base','--is-ancestor',rev,'origin/main'],cwd=ROOT,check=True)
    if not re.fullmatch('[0-9a-f]{40}',rev):
        raise ValueError('Invalid revision')
    if args.action in ('activate','update'):
        subprocess.run([sys.executable,'-I',str(ROOT/'scripts/compatibility.py'),
                        'release-check','--ref',rev],cwd=ROOT,check=True)
    native = args.action=='stage-native'
    if native:
        require_main(rev)
    bundle = package(rev, web=args.action in ('check-update','update'), native=native)
    installer, installer_rev = '', ''
    if args.action in ('check-update','update'):
        installer_rev=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
        subprocess.run(['git','merge-base','--is-ancestor',installer_rev,'origin/main'],cwd=ROOT,check=True)
        installer=subprocess.check_output(['git','show',installer_rev+':deploy/update_114_pool.py'],cwd=ROOT).decode()
    code=f'installer={installer!r}\ninstaller_rev={installer_rev!r}\nrevision={rev!r}\naction={args.action!r}\nbundle={bundle!r}\n'+REMOTE
    ssh=['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8',
         '-o','ClearAllForwardings=yes',args.host,'sudo -n /usr/bin/python3 -I -B -']
    subprocess.run(ssh,input=code.encode(),check=True)


if __name__=='__main__':
    main()
