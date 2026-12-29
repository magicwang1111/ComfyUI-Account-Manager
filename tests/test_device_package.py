import shutil
import subprocess
import sys
from zipfile import ZipFile

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

from test_device_registration import issuer
from tools.package_device import build


def test_packages(tmp_path):
    ca, _ = issuer()
    root = tmp_path/'lab.pem'
    root.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    pin = ca.fingerprint(hashes.SHA256()).hex()
    for wrong, port in [('b'*64,9180), (pin,8444)]:
        with pytest.raises(ValueError):
            build(root,wrong,tmp_path,port)
    build(root,pin,tmp_path)
    assert len(list(tmp_path.glob('*.zip'))) == 2
    with pytest.raises(FileExistsError):
        build(root,pin,tmp_path)
    for archive in tmp_path.glob('*.zip'):
        with ZipFile(archive) as z:
            assert z.read('ComfyUI-Device/root.cer') == ca.public_bytes(serialization.Encoding.DER)
            for name in z.namelist():
                data = z.read(name)
                assert b'PRIVATE KEY' not in data
                if name.endswith(('.ps1','.command')):
                    assert pin.upper().encode() in data and b'https://localhost:9180/login' in data
                    assert b'@PIN@' not in data and b'@PORT@' not in data
                if name.endswith('.command'):
                    assert z.getinfo(name).external_attr >> 16 & 0o111 and b'\r' not in data
                    if sys.platform != 'win32' and shutil.which('bash'):
                        subprocess.run(['bash','-n'],input=data,check=True)
                if name.endswith('.ps1') and sys.platform == 'win32':
                    script = tmp_path/'example.ps1'
                    script.write_bytes(data)
                    command = ['powershell.exe','-NoProfile','-NonInteractive','-File',str(script)]
                    csr = x509.load_pem_x509_csr(subprocess.check_output(command+['-TestRequest']))
                    assert csr.is_signature_valid and csr.public_key().key_size == 2048
                    subprocess.run(command+['-PreviewDirectory',str(tmp_path)],check=True,timeout=25)
                    for step in ('register','pending'):
                        assert (tmp_path/f'{step}.png').stat().st_size > 4000


def test_114_packages(tmp_path, monkeypatch):
    ca, _ = issuer()
    root = tmp_path/'root.cer'
    root.write_bytes(ca.public_bytes(serialization.Encoding.DER))
    pin = ca.fingerprint(hashes.SHA256()).hex().upper()
    with pytest.raises(ValueError, match='remain separate'):
        build(root, pin, tmp_path, production_114=True)
    monkeypatch.setattr('tools.package_device.ROOT_114', pin)
    with pytest.raises(ValueError, match='remain separate'):
        build(root, pin, tmp_path)
    with pytest.raises(ValueError, match='fixed'):
        build(root, pin, tmp_path, 9181, production_114=True)
    build(root, pin, tmp_path, production_114=True)
    archives = list(tmp_path.glob('ComfyUI-Device-*-114-*.zip'))
    assert len(archives) == 2
    for archive in archives:
        with ZipFile(archive) as z:
            assert z.read('ComfyUI-Device/root.cer') == root.read_bytes()
            for name in z.namelist():
                data = z.read(name)
                assert b'PRIVATE KEY' not in data and b'localhost' not in data
                assert b'@TRUST@' not in data
                if name.endswith('README.txt'):
                    assert b'SHA-256' not in data and b'https://172.16.4.114/' in data
                if name.endswith(('.ps1', '.command')):
                    assert pin.encode() in data and b'https://172.16.4.114:9445' in data
                    assert b"'https://172.16.4.114/'" in data and b'@HOST@' not in data
                if name.endswith('.command'):
                    assert b'-s 172.16.4.114' in data
                    if sys.platform != 'win32' and shutil.which('bash'):
                        subprocess.run(['bash', '-n'], input=data, check=True)
