param(
    [Parameter(Mandatory)][string]$WebViewSdk,
    [Parameter(Mandatory)][string]$Backend,
    [Parameter(Mandatory)][string]$Output,
    [Parameter(Mandatory)][version]$Version,
    [Parameter(Mandatory)][string]$SigningKey,
    [string]$ReleaseTag,
    [string]$ExpectedPublicKey,
    [switch]$UpdateTest
)

$ErrorActionPreference = 'Stop'
if (!$ReleaseTag) { $ReleaseTag = "v$Version" }
if ($ReleaseTag -cne "$Version" -and $ReleaseTag -cne "v$Version") {
    throw "ReleaseTag must be $Version or v$Version and match the published GitHub tag."
}
$sdk = (Resolve-Path -LiteralPath $WebViewSdk).Path
$backendDirectory = (Resolve-Path -LiteralPath $Backend).Path
function Assert-PackageFile([string]$Root, [string]$Name, [string]$Component) {
    $path = Join-Path $Root $Name
    if (!(Test-Path -LiteralPath $path -PathType Leaf) -or (Get-Item -LiteralPath $path).Length -eq 0) {
        throw "Incomplete $Component package: $Name is missing or empty."
    }
}

foreach ($name in @('AnalitikWorkspaceServer.exe', '_internal/base_library.zip', '_internal/python311.dll',
        '_internal/toolkit/MCP_Toolkit.epf', '_internal/toolkit/MCP_Toolkit_x86.epf', '_internal/static/index.html',
        '_internal/resources/pii/manifest.json', '_internal/resources/pii/LICENSES.md')) {
    Assert-PackageFile $backendDirectory $name 'backend'
}

$staticDirectory = Join-Path $backendDirectory '_internal/static'
$index = Get-Content -LiteralPath (Join-Path $staticDirectory 'index.html') -Raw -Encoding utf8
$references = [regex]::Matches($index, '(?:src|href)="/(?<name>assets/[A-Za-z0-9._-]+)"') |
    ForEach-Object { $_.Groups['name'].Value }
foreach ($extension in @('js', 'css')) {
    if (!($references -match "\.$extension$")) { throw "Incomplete backend package: index.html does not reference a .$extension asset." }
}
foreach ($name in $references) { Assert-PackageFile $staticDirectory $name 'web interface' }

$piiDirectory = Join-Path $backendDirectory '_internal/resources/pii'
$assetManifest = (Get-Content -LiteralPath (Join-Path $piiDirectory 'manifest.json') -Raw -Encoding utf8) | ConvertFrom-Json
foreach ($name in @('navec_news_v1_1B_250K_300d_100q.tar', 'slovnet_ner_news_v1.tar', 'tessdata/rus.traineddata', 'tessdata/eng.traineddata')) {
    Assert-PackageFile $piiDirectory $name 'OCR/NER'
    $entries = @($assetManifest.assets | Where-Object { $_.path -ceq $name })
    if ($entries.Count -ne 1 -or $entries[0].sha256 -notmatch '^[0-9a-fA-F]{64}$' -or
        (Get-FileHash -LiteralPath (Join-Path $piiDirectory $name) -Algorithm SHA256).Hash -ine $entries[0].sha256) {
        throw "Incomplete backend package: local model $name differs from its SHA-256 manifest."
    }
}
foreach ($library in @(@{Directory = 'tesserocr'; Mask = 'tesserocr.*-win_amd64.pyd'},
        @{Directory = 'tesserocr.libs'; Mask = 'tesseract*.dll'}, @{Directory = 'tesserocr.libs'; Mask = 'leptonica*.dll'})) {
    $nativePath = Join-Path $backendDirectory ('_internal/' + $library.Directory)
    if (!(Test-Path -LiteralPath $nativePath -PathType Container) -or
        !(Get-ChildItem -LiteralPath $nativePath -File -Filter $library.Mask | Where-Object { $_.Length -gt 0 })) {
        throw "Incomplete backend package: native OCR library $($library.Mask) is missing or empty."
    }
}
foreach ($name in @('lib/net462/Microsoft.Web.WebView2.Core.dll', 'lib/net462/Microsoft.Web.WebView2.WinForms.dll',
        'runtimes/win-x64/native/WebView2Loader.dll', 'LICENSE.txt')) {
    Assert-PackageFile $sdk $name 'WebView2 SDK'
}
$compiler = Join-Path $env:windir 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$core = Join-Path $sdk 'lib\net462\Microsoft.Web.WebView2.Core.dll'
$forms = Join-Path $sdk 'lib\net462\Microsoft.Web.WebView2.WinForms.dll'
$sources = Get-ChildItem -LiteralPath $PSScriptRoot -Filter '*.cs' | Select-Object -ExpandProperty FullName
$desktopManifest = Join-Path $PSScriptRoot 'AnalitikWorkspace.manifest'
$icon = Join-Path $PSScriptRoot '..\web\src\assets\app.ico'
$compileOptions = @()
if ($UpdateTest) { $compileOptions += '/define:UPDATE_TEST' }
$rsa = [Security.Cryptography.RSA]::Create(3072)
try {
    $scope = [Security.Cryptography.DataProtectionScope]::CurrentUser
    $keyPath = [IO.Path]::GetFullPath($SigningKey)
    if (Test-Path -LiteralPath $keyPath -PathType Leaf) {
        $encrypted = [IO.File]::ReadAllBytes($keyPath)
        $key = [Security.Cryptography.ProtectedData]::Unprotect($encrypted, $null, $scope)
        try { $rsa.FromXmlString([Text.Encoding]::UTF8.GetString($key)) }
        finally { [Array]::Clear($key, 0, $key.Length) }
    } else {
        if (!$UpdateTest -or $ExpectedPublicKey) { throw 'The existing DPAPI release signing key is required.' }
        $key = [Text.Encoding]::UTF8.GetBytes($rsa.ToXmlString($true))
        try { [IO.File]::WriteAllBytes($keyPath, [Security.Cryptography.ProtectedData]::Protect($key, $null, $scope)) }
        finally { [Array]::Clear($key, 0, $key.Length) }
    }
    $publicXml = $rsa.ToXmlString($false)
    if ($ExpectedPublicKey) {
        $expected = [Security.Cryptography.RSA]::Create()
        try {
            $expected.FromXmlString([IO.File]::ReadAllText((Resolve-Path -LiteralPath $ExpectedPublicKey).Path))
            if ($publicXml -cne $expected.ToXmlString($false)) { throw 'The signing key differs from the preceding release public key.' }
        } finally { $expected.Dispose() }
    }
    $outputDirectory = (New-Item -ItemType Directory -Force -Path $Output).FullName
    $app = Join-Path $outputDirectory 'AnalitikWorkspace'
    if (Test-Path -LiteralPath $app) { throw "Choose an output directory without an existing AnalitikWorkspace folder: $Output" }
    New-Item -ItemType Directory -Path $app | Out-Null
    & $compiler /nologo /target:winexe /platform:x64 /codepage:65001 "/out:$app\AnalitikWorkspace.exe" "/win32manifest:$desktopManifest" "/win32icon:$icon" "/resource:$icon,AnalitikWorkspace.ico" /reference:System.Net.Http.dll /reference:System.Web.Extensions.dll /reference:System.IO.Compression.dll /reference:System.IO.Compression.FileSystem.dll "/reference:$core" "/reference:$forms" @compileOptions @sources
    if ($LASTEXITCODE -ne 0) { throw 'Desktop compilation failed.' }
    Copy-Item -LiteralPath $core,$forms,(Join-Path $sdk 'runtimes\win-x64\native\WebView2Loader.dll'),(Join-Path $sdk 'LICENSE.txt') -Destination $app
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'AnalitikWorkspace.exe.config') -Destination $app
    Copy-Item -LiteralPath $backendDirectory -Destination (Join-Path $app 'server') -Recurse
    [IO.File]::WriteAllText((Join-Path $app 'version.txt'), $Version.ToString())
    [IO.File]::WriteAllText((Join-Path $app 'release-tag.txt'), $ReleaseTag)
    [IO.File]::WriteAllText((Join-Path $app 'release-public-key.xml'), $publicXml)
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
