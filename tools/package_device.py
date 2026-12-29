"""Package isolated or 114 employee enrollment tools. Only an independently approved public HTTPS root is accepted."""
import argparse
import base64
import os
import subprocess
from tempfile import TemporaryDirectory
from datetime import datetime, timezone
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization

TEMPLATES = Path(__file__).resolve().parents[1] / 'deploy/device'
OLD_ROOT = '36386B035A8BDDDD6443D0026229AD71D8EDD7F550E80DCCB0D47DF2DCF449F7'
ROOT_114 = '9012E627CC5DB1D0E726581F673145D4EF3D6C80196603A7CEA4B82986B4EE37'


def compile_windows(source, *, harness=None):
    """Use the inbox .NET Framework compiler on the release workstation only."""
    framework = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'Microsoft.NET'
    compiler = next((p for root in ('Framework64', 'Framework')
                     if (p := framework / root / 'v4.0.30319/csc.exe').is_file()), None)
    if not compiler:
        raise RuntimeError('Build the Windows client on Windows with .NET Framework 4.8 installed')
    with TemporaryDirectory(prefix='am-device-') as work:
        path = Path(work)
        (path / 'Device.cs').write_text(source, encoding='utf-8-sig')
        cmd = [str(compiler), '/nologo', '/optimize+', '/platform:anycpu', '/codepage:65001',
               '/out:ComfyUI-Device.exe', '/r:System.Security.dll', '/r:System.Web.Extensions.dll',
               '/r:System.Windows.Forms.dll', '/r:System.Drawing.dll', 'Device.cs',
               str(TEMPLATES / 'RegistrationForm.cs')]
        if harness is None:
            cmd.insert(1, '/target:winexe')
        else:
            cmd[1:1] = ['/target:exe', '/main:Smoke']
            cmd.append(str(harness.resolve()))
        subprocess.run(cmd, cwd=path, check=True, timeout=40)
        return (path / 'ComfyUI-Device.exe').read_bytes()


def build(root, approved, out, port=None, *, production_114=False, mac_only=False):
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
        if production_114:
            trust = ('请确认安装包来自公司管理员。安装后本账号将信任公司证书，也会影响其他网站的信任。是否继续？'
                     if filename.endswith('cs.in') else '请确认安装包来自公司管理员。是否为公司网站安装登录所需的证书？')
        else:
            trust = f'仅限隔离测试。安装前请核对根证书 SHA-256 指纹 {pin}。这会影响网站信任设置。'
        return ((TEMPLATES/filename).read_text(encoding='utf-8-sig').replace('@PIN@', pin)
                .replace('@ROOT@', base64.b64encode(der).decode('ascii'))
                .replace('@HOST@', host).replace('@LOGIN@', login).replace('@TRUST@', trust)
                .replace('@NOT_BEFORE@', ca.not_valid_before_utc.strftime('%Y%m%d%H%M%S')))

    packages = []
    if not mac_only:
        packages.append(('Windows', {'ComfyUI-Device.exe': compile_windows(render('Device.cs.in'))}))
    packages.append(('macOS', {'ComfyUI-Device.command': render('register.command.in').encode(), 'root.cer': der}))
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    for platform, files in packages:
        archive = out / f'ComfyUI-Device-{platform}-{label}-{pin[:12]}.zip'
        usage = (f'ComfyUI 生成入口  {login}  请收藏。收到开放通知后使用。'
                 if production_114 else f'仅供 {login} 隔离验收，禁止分发给正式员工。请核对 SHA-256 {pin}')
        guide = f'''{usage}
1. 在办公电脑上完整解压管理员发的压缩包，双击 {next(iter(files))}。
2. 填写姓名和用户名，提交申请。如提示安装，请确认是自己刚发起的操作。
3. 把姓名、设备编号和申请编号发给管理员，保持窗口打开。
4. 获批后 12 小时内，用手机上的 Google 身份验证器扫码，再将 6 位动态码填回电脑。
以后直接打开上方网址，输入新的动态码。不要向任何人发送二维码或动态码。
若网页仍提示注册，请完全退出浏览器后重新打开上方网址。若被系统拦截，请停止并联系管理员。
'''
        with ZipFile(archive,'x') as z:
            for name, data in dict(files, **{'README.txt':guide.encode('utf-8-sig')}).items():
                entry = ZipInfo('ComfyUI-Device/'+name)
                entry.create_system = 3
                entry.external_attr = (0o100755 if name.endswith('.command') else 0o100644) << 16
                z.writestr(entry, data, compress_type=ZIP_DEFLATED)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('sha256')
    parser.add_argument('output', type=Path)
    parser.add_argument('--mac-only', action='store_true', help='Build macOS only on a non-Windows workstation')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--port', type=int, help='localhost test port (default 9180)')
    mode.add_argument('--production-114', action='store_true', help='use the pinned 114 root and fixed endpoints')
    args = parser.parse_args()
    build(args.root, args.sha256, args.output, args.port, production_114=args.production_114, mac_only=args.mac_only)
