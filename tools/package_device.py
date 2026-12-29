"""Package isolated enrollment tools. Only an independently approved public HTTPS root is accepted."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

TEMPLATES = Path(__file__).resolve().parents[1] / 'deploy/device'
OLD_ROOT = '36386B035A8BDDDD6443D0026229AD71D8EDD7F550E80DCCB0D47DF2DCF449F7'


def build(root, approved, out, port=9180):
    raw = root.read_bytes()
    pem = raw.startswith(b'-----BEGIN CERTIFICATE-----')
    ca = (x509.load_pem_x509_certificate if pem else x509.load_der_x509_certificate)(raw)
    der = ca.public_bytes(serialization.Encoding.DER)
    pin = ca.fingerprint(hashes.SHA256()).hex().upper()
    if (pin == OLD_ROOT or pin != approved.replace(':','').upper() or port not in range(9180,9184)
            or (raw.replace(b'\r\n', b'\n').strip() != ca.public_bytes(serialization.Encoding.PEM).strip() if pem else raw != der)
            or not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            or not ca.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
            or not ca.not_valid_before_utc <= datetime.now(timezone.utc) < ca.not_valid_after_utc):
        raise ValueError('expected approved, valid, public lab root and isolated login port')
    ca.verify_directly_issued_by(ca)

    def render(filename):
        return ((TEMPLATES/filename).read_text(encoding='utf-8-sig').replace('@PIN@', pin)
                .replace('@PORT@', str(port)).replace('@NOT_BEFORE@', ca.not_valid_before_utc.strftime('%Y%m%d%H%M%S')))

    windows = {'ComfyUI-Device.bat': b'@echo off\r\n"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -NoProfile -STA -File "%~dp0register.ps1"\r\nif errorlevel 1 pause\r\n',
               'register.ps1':render('register.ps1.in').replace('\n','\r\n').encode('utf-8-sig')}
    mac = {'ComfyUI-Device.command':render('register.command.in').encode()}
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    for platform, files in [('Windows', windows), ('macOS', mac)]:
        archive = out / f'ComfyUI-Device-{platform}-LAB-{pin[:12]}.zip'
        guide = f'''仅供 localhost 隔离验收，禁止分发给正式员工。
从可信渠道获取，先独立核对压缩包及根证书指纹。完整解压后双击 {next(iter(files))}。
请在独立测试账户下运行。安装根证书会改变信任设置，Windows 信任范围可能超过测试网站。
若被系统拦截，停止并联系管理员，不要关闭系统保护。请保留窗口等待审批。
SHA-256  {pin}
'''
        with ZipFile(archive,'x') as z:
            for name, data in dict(files, **{'root.cer':der, 'README.txt':guide.encode('utf-8-sig')}).items():
                entry = ZipInfo('ComfyUI-Device/'+name)
                entry.create_system = 3
                entry.external_attr = (0o100755 if name.endswith('.command') else 0o100644) << 16
                z.writestr(entry, data, compress_type=ZIP_DEFLATED)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('sha256')
    parser.add_argument('output', type=Path)
    parser.add_argument('--port', type=int, default=9180)
    args = parser.parse_args()
    build(args.root, args.sha256, args.output, args.port)
