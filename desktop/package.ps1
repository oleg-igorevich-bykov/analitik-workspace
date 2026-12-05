param(
    [Parameter(Mandatory)][string]$WebViewSdk,
    [Parameter(Mandatory)][string]$Backend,
    [Parameter(Mandatory)][string]$Output,
    [Parameter(Mandatory)][version]$Version,
    [Parameter(Mandatory)][string]$SigningKey,
    [string]$ReleaseTag,
    [switch]$UpdateTest
)

$ErrorActionPreference = 'Stop'
if (!$ReleaseTag) { $ReleaseTag = "v$Version" }
if ($ReleaseTag -cne "$Version" -and $ReleaseTag -cne "v$Version") {
    throw "ReleaseTag must be $Version or v$Version and match the published GitHub tag."
}
$sdk = (Resolve-Path -LiteralPath $WebViewSdk).Path
$backendDirectory = (Resolve-Path -LiteralPath $Backend).Path
if (!(Test-Path -LiteralPath (Join-Path $backendDirectory 'AnalitikWorkspaceServer.exe'))) { throw 'Expected a packaged backend.' }
$outputDirectory = (New-Item -ItemType Directory -Force -Path $Output).FullName
$app = Join-Path $outputDirectory 'AnalitikWorkspace'
if (Test-Path -LiteralPath $app) { throw "Choose an output directory without an existing AnalitikWorkspace folder: $Output" }
New-Item -ItemType Directory -Path $app | Out-Null
$compiler = Join-Path $env:windir 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$core = Join-Path $sdk 'lib\net462\Microsoft.Web.WebView2.Core.dll'
$forms = Join-Path $sdk 'lib\net462\Microsoft.Web.WebView2.WinForms.dll'
$sources = Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.cs' | Select-Object -ExpandProperty FullName
$desktopManifest = Join-Path $PSScriptRoot 'AnalitikWorkspace.manifest'
$icon = Join-Path $PSScriptRoot '..\web\src\assets\app.ico'
$compileOptions = @()
if ($UpdateTest) { $compileOptions += '/define:UPDATE_TEST' }
& $compiler /nologo /target:winexe /platform:x64 /codepage:65001 "/out:$app\AnalitikWorkspace.exe" "/win32manifest:$desktopManifest" "/win32icon:$icon" "/resource:$icon,AnalitikWorkspace.ico" /reference:System.Net.Http.dll /reference:System.Web.Extensions.dll /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll "/reference:$core" "/reference:$forms" @compileOptions @sources
if ($LASTEXITCODE -ne 0) { throw 'Desktop compilation failed.' }
Copy-Item -LiteralPath $core,$forms,(Join-Path $sdk 'runtimes\win-x64\native\WebView2Loader.dll'),(Join-Path $sdk 'LICENSE.txt') -Destination $app
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'AnalitikWorkspace.exe.config') -Destination $app
Copy-Item -LiteralPath $backendDirectory -Destination (Join-Path $app 'server') -Recurse
[IO.File]::WriteAllText((Join-Path $app 'version.txt'), $Version.ToString())
[IO.File]::WriteAllText((Join-Path $app 'release-tag.txt'), $ReleaseTag)

$rsa = [Security.Cryptography.RSA]::Create(3072)
try {
    $scope = [Security.Cryptography.DataProtectionScope]::CurrentUser
    $keyPath = [IO.Path]::GetFullPath($SigningKey)
    if (Test-Path -LiteralPath $keyPath) {
        $encrypted = [IO.File]::ReadAllBytes($keyPath)
        $key = [Security.Cryptography.ProtectedData]::Unprotect($encrypted, $null, $scope)
        try { $rsa.FromXmlString([Text.Encoding]::UTF8.GetString($key)) }
        finally { [Array]::Clear($key, 0, $key.Length) }
    } else {
        $key = [Text.Encoding]::UTF8.GetBytes($rsa.ToXmlString($true))
        try { [IO.File]::WriteAllBytes($keyPath, [Security.Cryptography.ProtectedData]::Protect($key, $null, $scope)) }
        finally { [Array]::Clear($key, 0, $key.Length) }
    }
    [IO.File]::WriteAllText((Join-Path $app 'release-public-key.xml'), $rsa.ToXmlString($false))
    $zip = Join-Path $outputDirectory 'AnalitikWorkspace-win-x64.zip'
    [IO.Compression.ZipFile]::CreateFromDirectory($app, $zip, [IO.Compression.CompressionLevel]::Fastest, $true)
    $manifest = [ordered]@{
        version = $Version.ToString()
        sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $zip).Hash
        toolkitX64 = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $backendDirectory '_internal/toolkit/MCP_Toolkit.epf')).Hash
        toolkitX86 = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $backendDirectory '_internal/toolkit/MCP_Toolkit_x86.epf')).Hash
        backend = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $backendDirectory 'AnalitikWorkspaceServer.exe')).Hash
    } | ConvertTo-Json
    $bytes = [Text.Encoding]::UTF8.GetBytes($manifest)
    [IO.File]::WriteAllBytes((Join-Path $outputDirectory 'manifest.json'), $bytes)
    [IO.File]::WriteAllBytes((Join-Path $outputDirectory 'manifest.sig'), $rsa.SignData($bytes,
        [Security.Cryptography.HashAlgorithmName]::SHA256, [Security.Cryptography.RSASignaturePadding]::Pkcs1))
    Get-Item -LiteralPath $zip | Select-Object FullName,Length
} finally { $rsa.Dispose() }
