"""Upload only committed, explicitly listed 114 modules. No configuration or user data."""
import argparse
import base64
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
FILES = [f'deploy/{n}.py' for n in ('business_nodes canvas_114 canvas_events canvas_media canvas_workspace '
         'pool_home pool_media pool_worker pool_calls pool_checkpoint provider_client provider_faults provider_fields provider_methods '
         'provider_video provider_wire provider_worker pool_dispatch install_114_pool handover_114_pool').split()]
FILES += ['utils/checkpoint.py','utils/executor_compat.py','utils/scheduler_store.py', 'monitor/pool_gateway.py', 'monitor/staff_114.py', 'monitor/source.py']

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
    if not re.fullmatch('(deploy|monitor|utils)/[a-z0-9_]+[.]py',name):
        raise ValueError('Unexpected release member')
    path=root/name
    path.parent.mkdir(exist_ok=True)
    if path.resolve()!=path:
        raise ValueError('Invalid release path')
    raw=data.encode()
    compile(raw,name,'exec')
    if path.exists():
        if path.read_bytes()!=raw:
            raise RuntimeError('Release is immutable')
    else:
        with path.open('xb') as f:
            f.write(raw)
print('release',revision,flush=True)
if action != 'stage':
    sys.exit(sp.call(['/usr/bin/python3','-I','-B',str(root/'deploy/install_114_pool.py'),action]))
'''


def package(rev):
    raw = subprocess.check_output(['git','archive',rev,'--',*FILES],cwd=ROOT)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        src = {name:archive.extractfile(name).read().decode().replace('\r\n','\n') for name in FILES}
    return base64.b64encode(zlib.compress(json.dumps(src,ensure_ascii=False).encode(),9)).decode()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('host',help='SSH config alias for the managed 114 server')
    parser.add_argument('action',choices=('stage','trial','stop-trial','status','preflight','activate'))
    parser.add_argument('--rev',default='HEAD')
    args=parser.parse_args()
    if args.host.startswith('-') or args.rev.startswith('-'):
        parser.error('Invalid host or revision')
    rev=subprocess.check_output(['git','rev-parse','--verify',args.rev+'^{commit}'],cwd=ROOT,text=True).strip()
    subprocess.run(['git','merge-base','--is-ancestor',rev,'origin/main'],cwd=ROOT,check=True)
    if not re.fullmatch('[0-9a-f]{40}',rev):
        raise ValueError('Invalid revision')
    code=f'revision={rev!r}\naction={args.action!r}\nbundle={package(rev)!r}\n'+REMOTE
    ssh=['ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8',
         '-o','ClearAllForwardings=yes',args.host,'sudo -n /usr/bin/python3 -I -B -']
    subprocess.run(ssh,input=code.encode(),check=True)


if __name__=='__main__':
    main()
