"""Exercise the real DPAPI and HttpClient code with a temporary synthetic identity and loopback HTTP.
Does not install a URI handler, change certificate stores, send a real credential or test mTLS.
"""
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_POST(self):
        data=self.rfile.read(int(self.headers.get('Content-Length','0')))
        if self.path=='/am/api/activate':
            assert self.headers.get('X-AM-Install')=='1' and not data
            return self.reply({'credential':token})
        assert self.path=='/upload/image' and content in data
        assert self.headers['Authorization']=='Bearer '+token
        return self.reply({'name':'media.png'})

    def do_GET(self):
        assert self.headers['Authorization']=='Bearer '+token
        if self.path=='/view':
            return self.reply(content)
        assert self.path=='/am/api/me'
        self.reply({'username':'测试员工'})

    def reply(self,data):
        self.send_response(200)
        binary=isinstance(data,bytes)
        self.send_header('Content-Type','application/octet-stream' if binary else 'application/json')
        payload=data if binary else json.dumps(data,ensure_ascii=False).encode()
        self.send_header('Content-Length',str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def test(root,port):
    script=Path(__file__).resolve().parents[2]/'client/comfy_am/windows.ps1'
    source=script.read_text('utf8')
    source=source[:source.index('    $root =')]+'''    $root = $PSScriptRoot
    $file = Join-Path $root 'credential.dpapi'
    $certs = @([pscustomobject]@{Thumbprint='synthetic'})
'''+source[source.index('    $activate ='):]
    source=source[:source.index('    $rsa =')]+source[source.index('    $handler ='):]
    source=source.replace('    [void]$handler.ClientCertificates.Add($cert)','')
    source=source.replace('https://172.16.4.114',f'http://127.0.0.1:{port}')
    assert 'https://' not in source and 'Cert:' not in source and 'LocalApplicationData' not in source
    sample=root/'test.ps1'
    sample.write_text(source,'ascii')
    def run(method,path,**kwargs):
        result=subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-File',str(sample)],
                input=json.dumps(dict(method=method,path=path,**kwargs),default=str).encode(),
                capture_output=True,timeout=20,check=True)
        assert token.encode() not in result.stdout+result.stderr
        return json.loads(result.stdout)
    assert run('GET','/am/api/me')=={'error':'local_auth'}
    sample.write_text(source.replace("@([pscustomobject]@{Thumbprint='synthetic'})",
                        "@([pscustomobject]@{Thumbprint='a'},[pscustomobject]@{Thumbprint='b'})"),'ascii')
    assert run('ACTIVATE','/am/api/me')=={'error':'multiple_devices'}
    assert not (root/'credential.dpapi').exists()
    sample.write_text(source,'ascii')
    for _ in range(2):
        assert run('ACTIVATE','/am/api/me')=={'username':'测试员工'}
        assert token.encode() not in (root/'credential.dpapi').read_bytes()
        assert run('GET','/am/api/me')=={'username':'测试员工'}
    upload=root/'商品 甲.png'
    upload.write_bytes(content)
    assert run('POST','/upload/image',upload=upload)=={'name':'media.png'}
    dest=root/'结果 乙.part'
    assert run('GET','/view',download=dest)=={'downloaded':True} and dest.read_bytes()==content
    assert not list(root.glob('*.old'))


if __name__=='__main__':
    if sys.platform!='win32':
        raise SystemExit('此演练需使用 Windows')
    content=secrets.token_bytes(256*1024)
    token='am_live_'+secrets.token_hex(12)+'.'+secrets.token_urlsafe(32)
    with ThreadingHTTPServer(('127.0.0.1',0),Handler) as server, tempfile.TemporaryDirectory() as directory:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        try:
            test(Path(directory),server.server_port)
        finally:
            server.shutdown()
    print('PASS PowerShell HttpClient, DPAPI replace, restart, UTF-8, multipart and streaming. Synthetic identity only.')
