"""Opt-in Windows TPM trial. Only a synthetic account and a loopback TLS server.

Run directly with the Windows test environment. No certificate installation, production
connection, enrollment change, existing DPAPI file access or secret in the process arguments.
"""
import asyncio
import hashlib
import json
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
    import os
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
    sample = root/'trial.ps1'
    source = source[:source.index('    $root =')]+'    $root = $PSScriptRoot\n'+source[source.index('    $file ='):]
    source = source.replace('https://172.16.4.114','https://'+host)
    assert 'LocalApplicationData' not in source and source.count('https://')==1 and 'https://'+host in source
    sample.write_text(PIN.replace('FINGERPRINT',pin.upper())+source,'ascii')

    async def invoke(method='GET'):
        data = json.dumps(dict(method=method,path='/am/api/me')).encode()
        r = await asyncio.to_thread(subprocess.run,PS+['-File',str(sample)],input=data,
                                    capture_output=True,timeout=30,check=True)
        assert b'am_live_' not in r.stdout+r.stderr
        reply = json.loads(r.stdout)
        print(method,reply.get('error','ok'),flush=True)
        return reply

    try:
        assert (await invoke())['error']=='local_auth'
        employee.portal(auth,ctx,'s','u','apply',otp.now())
        identity = await invoke('ACTIVATE')
        assert identity['device_valid'] and identity['ip_match'] and identity['submit']
        assert b'am_live_' not in (root/'credential.dpapi').read_bytes()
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
