"""Package isolated or 114 employee enrollment tools. Only an independently approved public HTTPS root is accepted."""
import argparse
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

TEMPLATES = Path(__file__).resolve().parents[1] / 'deploy/device'
OLD_ROOT = '36386B035A8BDDDD6443D0026229AD71D8EDD7F550E80DCCB0D47DF2DCF449F7'
ROOT_114 = '9012E627CC5DB1D0E726581F673145D4EF3D6C80196603A7CEA4B82986B4EE37'


def build(root, approved, out, port=None, *, production_114=False):
    if production_114 and port is not None:
        raise ValueError('114 login URL is fixed')
    if port is None:
        port = 9180
    host = '172.16.4.114' if production_114 else 'localhost'
    login = f'https://{host}/' if production_114 else f'https://localhost:{port}/login'
    label = '114' if production_114 else 'LAB'
    raw = root.read_bytes()
    pem = raw.startswith(b'-----BEGIN CERTIFICATE-----')
    ca = (x509.load_pem_x509_certificate if pem else x509.load_der_x509_certificate)(raw)
    der = ca.public_bytes(serialization.Encoding.DER)
    pin = ca.fingerprint(hashes.SHA256()).hex().upper()
    if production_114 != (pin == ROOT_114):
        raise ValueError('114 production and lab roots must remain separate')
    if (pin == OLD_ROOT or pin != approved.replace(':','').upper() or port not in range(9180,9184)
            or (raw.replace(b'\r\n', b'\n').strip() != ca.public_bytes(serialization.Encoding.PEM).strip() if pem else raw != der)
            or not ca.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
            or not ca.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
            or not ca.not_valid_before_utc <= datetime.now(timezone.utc) < ca.not_valid_after_utc):
        raise ValueError('expected approved, valid, public HTTPS root and supported port')
    ca.verify_directly_issued_by(ca)

    def render(filename):
        return ((TEMPLATES/filename).read_text(encoding='utf-8-sig').replace('@PIN@', pin)
                .replace('@HOST@', host).replace('@LOGIN@', login)
                .replace('@NOT_BEFORE@', ca.not_valid_before_utc.strftime('%Y%m%d%H%M%S')))

    windows = {'ComfyUI-Device.bat': b'@echo off\r\n"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -NoProfile -STA -File "%~dp0register.ps1"\r\nif errorlevel 1 pause\r\n',
               'register.ps1':render('register.ps1.in').replace('\n','\r\n').encode('utf-8-sig')}
    mac = {'ComfyUI-Device.command':render('register.command.in').encode()}
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    for platform, files in [('Windows', windows), ('macOS', mac)]:
        archive = out / f'ComfyUI-Device-{platform}-{label}-{pin[:12]}.zip'
        usage = (f'仅供公司授权办公电脑使用。员工入口 {login}，请在管理员通知后操作。'
                 if production_114 else '仅供 localhost 隔离验收。使用独立测试账户，禁止分发给正式员工。')
        guide = f'''{usage}
从可信渠道获取，先独立核对压缩包及根证书指纹。完整解压后双击 {next(iter(files))}。
安装根证书会改变信任设置，Windows 信任范围可能超过本网站。
请核对电脑名和系统，填写姓名及用户名。只向管理员提供姓名、用户名、设备编号和申请编号。
获批后请在 10 分钟内完成 Google 验证器绑定。请勿发送二维码、密钥或动态码。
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
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--port', type=int, help='localhost test port (default 9180)')
    mode.add_argument('--production-114', action='store_true', help='use the pinned 114 root and fixed endpoints')
    args = parser.parse_args()
    build(args.root, args.sha256, args.output, args.port, production_114=args.production_114)
