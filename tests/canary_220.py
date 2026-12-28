"""Run one disposable CPU canary on 220. Requires authorization and an idle host."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time

import bcrypt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
import requests

import canary_client

REPO = Path(__file__).resolve().parents[1]
HOST = 'root@172.16.4.220'
SSH = ['ssh', '-oBatchMode=yes', '-oConnectTimeout=10']


def ssh(command, **kwargs):
    return subprocess.run([*SSH, HOST, command], check=True, **kwargs)


def prepare(root, revision, tag):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, tag)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-datetime.timedelta(minutes=2))
            .not_valid_after(now+datetime.timedelta(hours=2)).sign(key, hashes.SHA256()))
    (root/'client.pem').write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (root/'client.key').write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                     serialization.NoEncryption()))
    subprocess.run(['git', 'archive', '-o', str(root/'release.tar'), revision, 'monitor', 'utils',
                    'account-manager-web', 'web', 'account_manager.py', 'config.json', '__init__.py', 'nodes.py'],
                   cwd=REPO, check=True)
    return hashlib.sha256((root/'release.tar').read_bytes()).hexdigest()


def run(root, tag, checksum, applications_only):
    folder = '/var/tmp/' + tag
    passwords = {uid: secrets.token_urlsafe(24) for uid in ('gray-admin', 'gray-user')}
    accounts = {uid: dict(username='grayadmin' if uid == 'gray-admin' else 'test01', admin=uid == 'gray-admin',
                          password=bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()) for uid, pw in passwords.items()}
    ssh(f'umask 077; cat > {folder}/test-users.json; mkdir -m 755 {folder}/public', input=json.dumps(accounts).encode())
    subprocess.run(['scp', '-B', root/'client.pem', root/'release.tar', REPO/'tests/canary_server.py',
                    HOST+':'+folder+'/public/'], check=True)
    ssh(f'''set -e
cd {folder}/public
echo '{checksum}  release.tar' | sha256sum -c -
mkdir -p core/custom_nodes/ComfyUI-Account-Manager
tar xf release.tar -C core/custom_nodes/ComfyUI-Account-Manager
cd /mnt/ComfyUI
rsync -r --exclude='__pycache__' --exclude='*.pyc' alembic.ini alembic_db api_server app blueprints comfy comfy_api comfy_api_nodes comfy_config comfy_execution comfy_extras middleware utils *.py {folder}/public/core/
chmod -R a+rX {folder}/public
systemd-run --collect --unit={tag} -p DynamicUser=yes -p PrivateNetwork=yes -p PrivateTmp=yes \
-p LoadCredential=test-users.json:{folder}/test-users.json -p BindReadOnlyPaths={folder}/public:/opt/{tag} \
-p ProtectSystem=strict -p ProtectHome=yes -p NoNewPrivileges=yes -p RuntimeDirectory={tag} \
-p RuntimeDirectoryMode=0700 -p WorkingDirectory=/run/{tag} -p RuntimeMaxSec=1800 \
-p InaccessiblePaths=/mnt/ComfyUI -p CPUQuota=150% -p Nice=10 -p MemoryMax=3G \
-E HOME=/run/{tag} -E OMP_NUM_THREADS=1 /mnt/miniconda/envs/comfyui/bin/python /opt/{tag}/canary_server.py {'--applications-only' if applications_only else ''}''')
    ssh(f'''for i in $(seq 1 180); do
systemctl is-active --quiet {tag} || exit 1
if test -S /run/{tag}/8191.sock; then cat /run/{tag}/tls.pem; exit 0; fi
sleep 1
done; exit 1''', stdout=(root/'tls.pem').open('wb'))
    forwards = ['-L', f'127.0.0.1:28187:/run/{tag}/8187.sock', '-L', f'127.0.0.1:28191:/run/{tag}/8191.sock']
    with subprocess.Popen([*SSH, '-oExitOnForwardFailure=yes', '-N', *forwards, HOST]) as tunnel:
        try:
            os.environ['NO_PROXY'] = '127.0.0.1'
            for _ in range(30):
                if tunnel.poll() is not None:
                    raise RuntimeError('SSH forwarding failed')
                try:
                    if requests.get(canary_client.ADMIN+'/login', verify=str(root/'tls.pem'), timeout=3).status_code == 200:
                        break
                except requests.ConnectionError:
                    pass
                time.sleep(1)
            else:
                raise TimeoutError('monitor startup')
            canary_client.main(root, passwords, applications_only)
        finally:
            tunnel.terminate()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', required=True)
    parser.add_argument('--applications-only', action='store_true', help='Exercise staff approval without uploading or submitting a job')
    args = parser.parse_args()
    if not __debug__ or not re.fullmatch('[0-9a-f]{7,40}', args.revision):
        parser.error('enable assertions and specify a trusted commit hash')
    tag = 'amgray-' + secrets.token_hex(10)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        digest = prepare(root, args.revision, tag)
        ssh(f'mkdir -m 700 /var/tmp/{tag}')
        try:
            run(root, tag, digest, args.applications_only)
        finally:
            os.environ.pop('COMFY_API_KEY', None)
            ssh(f'''systemctl stop {tag} 2>/dev/null || ! systemctl is-active --quiet {tag} || exit 1
/usr/bin/python3 -c "import shutil; shutil.rmtree('/var/tmp/{tag}')"''')
