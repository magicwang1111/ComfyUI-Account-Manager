# Windows PowerShell 5.1+. Read-only jobs example using CurrentUser certificate storage and DPAPI.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][uri]$Base,
    [Parameter(Mandatory)][ValidatePattern('^[A-Fa-f0-9]{40}$')][string]$Thumbprint,
    [switch]$Enroll
)
$ErrorActionPreference = 'Stop'
if ($Base.Scheme -ne 'https' -or $Base.UserInfo -or $Base.Query -or $Base.Fragment -or $Base.AbsolutePath -ne '/') {
    throw 'Use a trusted HTTPS origin without any path or credentials.'
}
$certificate = Get-Item -LiteralPath "Cert:\CurrentUser\My\$Thumbprint"
if (-not $certificate.HasPrivateKey) { throw 'Client certificate requires a private key.' }
$hash = [Security.Cryptography.SHA256]::Create()
try {
    $fingerprint = [BitConverter]::ToString($hash.ComputeHash($certificate.RawData)).Replace('-', '')
    $slot = [BitConverter]::ToString($hash.ComputeHash([Text.Encoding]::UTF8.GetBytes($Base.AbsoluteUri + $fingerprint))).Replace('-', '')
} finally { $hash.Dispose() }
$dir = Join-Path $env:LOCALAPPDATA 'ComfyAccount'
$file = Join-Path $dir "$slot.dpapi"
if ($Enroll) {
    Write-Output "Check certificate SHA-256 in Security Center $fingerprint"
    $secret = Read-Host 'Enter the new API key' -AsSecureString
    New-Item -ItemType Directory -Path $dir -Force | Out-Null
    ConvertFrom-SecureString -SecureString $secret | Set-Content -LiteralPath $file -Encoding ASCII
    return
}
$secret = Get-Content -LiteralPath $file | ConvertTo-SecureString
$key = [System.Net.NetworkCredential]::new('', $secret).Password
try {
    if ($key -cnotmatch '^am_live_[a-f0-9]{24}\.[A-Za-z0-9_-]{43}$') { throw 'Invalid key format' }
    Invoke-RestMethod -Method Get -Uri ([uri]::new($Base, '/api/jobs?limit=20&offset=0')) -Certificate $certificate `
        -Headers @{ Authorization = "Bearer $key" } -TimeoutSec 30 -MaximumRedirection 0
} finally { $key = $null; $secret.Dispose() }
