"""Opt-in Windows TPM trial. Only a synthetic account and a loopback TLS server.

Run directly with the Windows test environment. No certificate installation, production
connection, enrollment change, existing DPAPI file access or secret in the process arguments.
"""
import asyncio
import hashlib
import json
import os
import zipfile
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
PS = ['powershell.exe', '-NoProfile', '-NonInteractive']


def public_leaf(source):
    selection = source[source.index('    $certs = @('):source.index('    if (!$certs.Count)')]
    probe = "$ErrorActionPreference='Stop'\n" + selection + r'''
    if ($certs.Count -ne 1) {exit 2}
    $rsa = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($certs[0])
    try {
        if ($rsa -isnot [Security.Cryptography.RSACng] -or $rsa.Key.ExportPolicy -ne 'None' -or
            $rsa.Key.IsEphemeral -or $rsa.Key.Provider.Provider -ne 'Microsoft Platform Crypto Provider') {exit 3}
        [Console]::OpenStandardOutput().Write($certs[0].RawData,0,$certs[0].RawData.Length)
    } finally {$rsa.Dispose()}
'''
    return subprocess.run(PS+['-Command',probe],capture_output=True,check=True,timeout=15).stdout


# This short-lived subprocess accepts just the exact ephemeral leaf with a matching name.
PIN = r'''
Add-Type -TypeDefinition @"
using System.Net;
using System.Net.Security;
using System.Security.Cryptography;
using System.Security.Cryptography.X509Certificates;
public static class Trial {
    public static void Pin() {
        ServicePointManager.ServerCertificateValidationCallback = (sender, cert, chain, errors) => {
            if (errors != SslPolicyErrors.None && errors != SslPolicyErrors.RemoteCertificateChainErrors) return false;
            using (var hash = SHA256.Create()) {
                return System.BitConverter.ToString(hash.ComputeHash(cert.GetRawCertData())).Replace("-", "") == "FINGERPRINT";
            }
        };
    }
}
"@
[Trial]::Pin()
'''


async def trial(root):
    from aiohttp.test_utils import TestServer, unused_port
    import pytest
    from monitor.staff_114 import application, Staff
    from monitor.pool_gateway import PoolTracker
    from monitor.store import Store as Index
    from monitor.canvas_tracking import install
    from monitor.security import employee
    from monitor.security.admin import write_policy
    from test_api_keys import tls_pair
    from test_employee_api import staff

    source = (ROOT/'client/comfy_am/windows.ps1').read_text('ascii')
    leaf = public_leaf(source)
    fingerprint = hashlib.sha256(leaf).hexdigest()
    auth, ctx, otp = staff.__wrapped__(root,pytest.MonkeyPatch())
    os.environ['AM114_VERIFIED_DEVICE_CERTS'] = fingerprint
    ctx['certificate'] = fingerprint
    with auth.store.db(True) as db:
        db.execute("UPDATE enrollments SET cert=? WHERE id='a'", (fingerprint,))
    auth.context = lambda *args: Staff.context(auth,*args)
    path = Index(root/'monitor.sqlite3').path
    install(path)
    port = unused_port()
    host = f'127.0.0.1:{port}'
    site = TestServer(application(auth,host,['127.0.0.1/32'],'shared',tracking=PoolTracker(path,auth)),port=port)
    tls,_,_,pin = tls_pair(root)
    tls.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    tls.load_verify_locations(cadata=leaf)
    tls.verify_mode = ssl.CERT_REQUIRED
    await site.start_server(ssl=tls)
    from monitor import employee_http
    from scripts.package_employee_client import build
    revision=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT,text=True).strip()
    package, manifest=build(revision)
    employee_http.WINDOWS_PACKAGE=root/'employee.zip'
    employee_http.WINDOWS_PACKAGE.write_bytes(package)
    expected=manifest['shared']['client/comfy-am.zip']
    os.environ['AM114_WINDOWS_SHA256']=expected
    local=root/'临时 客户端'
    pinned=PIN.replace('FINGERPRINT',pin.upper())
    # Obtain a clean client through the actual package route (no cookie or bearer).
    prefix=source[:source.index('    $call =')]
    cert=source[source.index('    $certs = @('):source.index('    $activate =')]
    handler=source[source.index('    $cert = $certs[0]'):source.index('    $base =')]
    fetch=root/'fetch.ps1'
    fetch.write_text(pinned+prefix+cert+handler+f"""
        $client.DefaultRequestHeaders.Add('X-AM-Install','1')
        $r=$client.GetAsync('https://{host}/am/api/client/windows').GetAwaiter().GetResult()
        if ($r.StatusCode -ne 200) {{exit 3}}
        [IO.File]::WriteAllBytes((Join-Path $PSScriptRoot 'download.zip'),$r.Content.ReadAsByteArrayAsync().GetAwaiter().GetResult())
    }} finally {{$client.Dispose(); $rsa.Dispose()}}
    """,'ascii')

    async def invoke(method='status'):
        r = await asyncio.to_thread(subprocess.run,[sys.executable,'-E','-s','-B','-m','comfy_am.cli',method,'--json'],
                                    env=dict(os.environ,LOCALAPPDATA=str(root)),cwd=local,
                                    capture_output=True,timeout=30)
        assert b'am_live_' not in r.stdout+r.stderr
        reply = json.loads(r.stdout)
        print(method,reply.get('error','ok'),flush=True)
        assert r.returncode==(0 if reply['ok'] else 2)
        return reply.get('data',reply)

    try:
        employee.portal(auth,ctx,'s','u','apply',otp.now())
        await asyncio.to_thread(subprocess.run,PS+['-File',str(fetch)],capture_output=True,timeout=30,check=True)
        download=root/'download.zip'
        assert hashlib.sha256(download.read_bytes()).hexdigest()==expected
        with zipfile.ZipFile(download) as archive:
            archive.extractall(local)
        assert (local/'REVISION').read_text().strip()==revision
        sample=local/'comfy_am/windows.ps1'
        assert sample.read_text('ascii')==source
        source = source[:source.index('    $root =')]+'    $root = $PSScriptRoot\n'+source[source.index('    $file ='):]
        source = source.replace('https://172.16.4.114','https://'+host)
        assert 'LocalApplicationData' not in source and source.count('https://')==1 and 'https://'+host in source
        sample.write_text(pinned+source,'ascii')
        print('PASS mTLS package and digest', revision, flush=True)
        assert (await invoke())['error']=='local_auth'
        identity = await invoke('activate')
        assert identity['device_valid'] and identity['ip_match'] and identity['submit']
        assert b'am_live_' not in (sample.parent/'credential.dpapi').read_bytes()
        with auth.store.db(True) as db:
            db.execute('DELETE FROM sessions')
            write_policy(db,'',dict(pause_api_submit=True))
        assert (await invoke())['submit'] is False
        with auth.store.db(True) as db:
            employee.revoke(db,'u',reset=True)
        assert (await invoke())['error']=='api_key_revoked'
        print('PASS Windows TPM mTLS, DPAPI, process restart after logout, pause and reset. Loopback only.')
    finally:
        await site.close()


if __name__=='__main__':
    if sys.platform!='win32' or not __debug__:
        raise SystemExit('Requires Windows and enabled assertions')
    sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(trial(Path(directory)))
