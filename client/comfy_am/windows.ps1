# Use the same non-exportable CNG key installed by the employee registration tool.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::InputEncoding = [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Net.Http
Add-Type -AssemblyName System.Security
$stage = 'local_device'
try {
    $call = [Console]::In.ReadToEnd() | ConvertFrom-Json
    $root = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'ComfyAM'
    $file = Join-Path $root 'credential.dpapi'
    $certs = @(Get-ChildItem Cert:\CurrentUser\My | Where-Object {
        $_.Subject -match '^CN=WIN-[A-F0-9]{10}$' -and $_.HasPrivateKey -and $_.NotAfter -gt (Get-Date) -and $_.NotBefore -le (Get-Date)
    } | Sort-Object NotBefore -Descending)
    if (!$certs.Count) {throw 'device'}
    $activate = $call.method -eq 'ACTIVATE'
    if ($activate -and $certs.Count -gt 1) {$stage='multiple_devices'; throw 'device'}
    if (!$activate) {
        $stage = 'local_auth'
        $bytes = [Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes($file),$null,'CurrentUser')
        $auth = [Text.Encoding]::UTF8.GetString($bytes) | ConvertFrom-Json
        $certs = @($certs | Where-Object {$_.Thumbprint -eq $auth.thumb})
    }
    $stage = 'local_device'
    $cert = $certs[0]
    $rsa = [Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($cert)
    if ($rsa -isnot [Security.Cryptography.RSACng] -or $rsa.Key.ExportPolicy -ne 'None' -or $rsa.Key.IsEphemeral -or
        $rsa.Key.Provider.Provider -notin @('Microsoft Platform Crypto Provider','Microsoft Software Key Storage Provider')) {throw 'device'}
    $handler = [Net.Http.HttpClientHandler]::new()
    $handler.AllowAutoRedirect = $false
    $handler.UseCookies = $false
    $handler.UseProxy = $false
    $handler.ClientCertificateOptions = 'Manual'
    [void]$handler.ClientCertificates.Add($cert)
    $client = [Net.Http.HttpClient]::new($handler)
    $client.Timeout = [TimeSpan]::FromSeconds(420)
    $base = 'https://172.16.4.114'
    $stage = 'network_error'
    if ($activate) {
        $client.DefaultRequestHeaders.Add('X-AM-Install','1')
        $response = $client.PostAsync($base+'/am/api/activate',$null).GetAwaiter().GetResult()
        if (!$response.IsSuccessStatusCode) {
            if ($response.Content.Headers.ContentType.MediaType -ne 'application/json') {throw 'activation'}
            [Console]::Write($response.Content.ReadAsStringAsync().GetAwaiter().GetResult());exit 0
        }
        $auth = @{thumb=$cert.Thumbprint;token=($response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json).credential}
        if ($auth.token -cnotmatch '^am_live_[0-9a-f]{24}\.[A-Za-z0-9_-]{43}$') {throw 'credential'}
        $stage = 'local_auth'
        [void][IO.Directory]::CreateDirectory($root)
        $sealed = [Security.Cryptography.ProtectedData]::Protect([Text.Encoding]::UTF8.GetBytes(($auth | ConvertTo-Json -Compress)),$null,'CurrentUser')
        $tmp = Join-Path $root ([Guid]::NewGuid().ToString())
        [IO.File]::WriteAllBytes($tmp,$sealed)
        try {
            if ([IO.File]::Exists($file)) {
                $backup = $tmp + '.old'
                [IO.File]::Replace($tmp,$file,$backup)
                [IO.File]::Delete($backup)
            } else {[IO.File]::Move($tmp,$file)}
        } finally {[IO.File]::Delete($tmp)}
        $call.method='GET'; $call.path='/am/api/me'
        $client.DefaultRequestHeaders.Clear()
    }
    if ($call.path -notmatch '^/[A-Za-z0-9]' -or $call.path.Contains('\')) {throw 'path'}
    $stage = 'network_error'
    $client.DefaultRequestHeaders.Authorization = [Net.Http.Headers.AuthenticationHeaderValue]::new('Bearer',$auth.token)
    if ($call.rid) {$client.DefaultRequestHeaders.Add('Idempotency-Key',[string]$call.rid)}
    $req=[Net.Http.HttpRequestMessage]::new([Net.Http.HttpMethod]::new($call.method),$base+$call.path)
    if ($call.upload) {
        $form=[Net.Http.MultipartFormDataContent]::new()
        $form.Add([Net.Http.StreamContent]::new([IO.File]::OpenRead($call.upload)),'image',('media'+[IO.Path]::GetExtension($call.upload)))
        if ($call.original_ref) {
            $field=[Net.Http.StringContent]::new($call.original_ref,[Text.Encoding]::UTF8)
            $form.Add($field,'original_ref')
        }
        $req.Content=$form
    } elseif ($call.body) {
        $req.Content=[Net.Http.StringContent]::new($call.body,[Text.Encoding]::UTF8,'application/json')
    }
    $response=$client.SendAsync($req,[Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
    if ($call.download -and $response.StatusCode -eq 200) {
        $dst=[IO.File]::Open($call.download,'CreateNew','Write','None')
        try {
            $response.Content.CopyToAsync($dst).GetAwaiter().GetResult() | Out-Null
            if ($dst.Length -ne $response.Content.Headers.ContentLength) {throw 'length'}
        } finally {$dst.Dispose()}
        [Console]::Write('{"downloaded":true}')
    } elseif ($response.Content.Headers.ContentType.MediaType -eq 'application/json') {
        [Console]::Write($response.Content.ReadAsStringAsync().GetAwaiter().GetResult())
    } else {throw 'response'}
} catch {
    [Console]::Write((@{error=$stage} | ConvertTo-Json -Compress))
} finally {
    if ($client) {$client.Dispose()}
    if ($req) {$req.Dispose()}
    if ($rsa) {$rsa.Dispose()}
}
