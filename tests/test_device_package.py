import base64
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

from test_device_registration import issuer
from monitor.security.device_registration import issue
from tools import package_device as package

WINDOWS = sys.platform == 'win32'


def check_archives(folder, ca, pin, host, login):
    archives = list(folder.glob('*.zip'))
    assert len(archives) == (2 if WINDOWS else 1)
    for archive in archives:
        with ZipFile(archive) as z:
            assert not any(name.endswith(('.bat','.ps1','.cmd')) for name in z.namelist())
            assert 'ComfyUI-Device/README.txt' in z.namelist()
            der = ca.public_bytes(serialization.Encoding.DER)
            for name in z.namelist():
                data = z.read(name)
                assert b'PRIVATE KEY' not in data and b'@TRUST@' not in data
                if name.endswith('.exe'):
                    assert data.startswith(b'MZ') and len(z.namelist()) == 2
                    for value in [pin, login, f'https://{host}:9445/', base64.b64encode(der).decode()]:
                        assert value.encode('utf-16le') in data
                    for bad in ('powershell', 'register.ps1', 'cmd.exe', '@ROOT@', '@PIN@', '@HOST@', '@LOGIN@'):
                        assert bad.encode('utf-16le') not in data and bad.encode() not in data
                if name.endswith('.command'):
                    assert z.read('ComfyUI-Device/root.cer') == der
                    assert z.getinfo(name).external_attr >> 16 & 0o111 and b'\r' not in data
                    assert pin.encode() in data and login.encode() in data and f'-s {host}'.encode() in data
                    assert f'https://{host}:9445'.encode() in data
                    if not WINDOWS and shutil.which('bash'):
                        subprocess.run(['bash','-n'],input=data,check=True)
                if name.endswith('README.txt'):
                    assert login.encode() in data and (b'SHA-256' in data) == (host == 'localhost')


def test_packages(tmp_path):
    ca, _ = issuer()
    root = tmp_path/'lab.pem'
    root.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    pin = ca.fingerprint(hashes.SHA256()).hex().upper()
    for wrong, port in [('b'*64,9180), (pin,8444)]:
        with pytest.raises(ValueError):
            package.build(root,wrong,tmp_path,port)
    package.build(root,pin,tmp_path,mac_only=not WINDOWS)
    with pytest.raises(FileExistsError):
        package.build(root,pin,tmp_path,mac_only=not WINDOWS)
    check_archives(tmp_path,ca,pin,'localhost','https://localhost:9180/login')


def test_114_packages(tmp_path, monkeypatch):
    ca, _ = issuer()
    root = tmp_path/'root.cer'
    root.write_bytes(ca.public_bytes(serialization.Encoding.DER))
    pin = ca.fingerprint(hashes.SHA256()).hex().upper()
    with pytest.raises(ValueError, match='remain separate'):
        package.build(root, pin, tmp_path, production_114=True)
    monkeypatch.setattr(package, 'ROOT_114', pin)
    with pytest.raises(ValueError, match='remain separate'):
        package.build(root, pin, tmp_path)
    with pytest.raises(ValueError, match='fixed'):
        package.build(root, pin, tmp_path, 9181, production_114=True)
    package.build(root, pin, tmp_path, production_114=True, mac_only=not WINDOWS)
    check_archives(tmp_path,ca,pin,'172.16.4.114','https://172.16.4.114/')


@pytest.mark.skipif(not WINDOWS, reason='Windows CNG, DPAPI, WinForms')
def test_native_request(tmp_path, monkeypatch):
    ca, signer = issuer()
    root = tmp_path/'lab.pem'
    root.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    compile_client = package.compile_windows
    harness = Path(__file__).with_name('device_smoke.cs')
    monkeypatch.setattr(package, 'compile_windows', lambda src: compile_client(src, harness=harness))
    package.build(root, ca.fingerprint(hashes.SHA256()).hex(), tmp_path)
    with ZipFile(next(tmp_path.glob('*Windows*.zip'))) as z:
        exe = z.extract('ComfyUI-Device/ComfyUI-Device.exe', tmp_path)
    with subprocess.Popen([exe], cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
        lines = []
        try:
            for line in process.stdout:
                lines.append(line)
                if line.startswith(b'-----END'):
                    break
            csr = x509.load_pem_x509_csr(b''.join(lines))
            assert csr.is_signature_valid and csr.public_key().key_size == 2048
            public = csr.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
            leaf = issue(ca, signer, dict(public=public,asset='WIN-A2B710F085'))
            process.communicate(base64.b64encode(leaf.public_bytes(serialization.Encoding.PEM))+b'\n', timeout=15)
        finally:
            if process.poll() is None:
                process.stdin.close()
                process.wait(timeout=10)
        assert process.returncode == 0
    state = (tmp_path/'application.bin').read_bytes()
    assert b'staff_one' not in state and b'BEGIN CERTIFICATE' not in state
    for step in ('register','pending'):
        assert (tmp_path/f'{step}.png').stat().st_size > 4000
