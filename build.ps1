param([switch]$Package, [switch]$DesktopBackend, [string]$Python = 'python')
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    Push-Location -LiteralPath 'web'
    try {
        & npm.cmd ci
        if ($LASTEXITCODE -ne 0) { throw 'Не удалось установить зависимости интерфейса.' }
        & npm.cmd run build
        if ($LASTEXITCODE -ne 0) { throw 'Не удалось собрать интерфейс.' }
    } finally { Pop-Location }
    if ($Package -or $DesktopBackend) {
        & $Python tools/prepare_pii_assets.py --check
        if ($LASTEXITCODE -ne 0) { throw 'Подготовьте локальные ресурсы OCR и NER командой python tools/prepare_pii_assets.py.' }
        $options = @('--noconfirm', 'AnalitikWorkspace.spec')
        if ($DesktopBackend) { $options += @('--', '--desktop-backend') }
        & $Python -m PyInstaller @options
        if ($LASTEXITCODE -ne 0) { throw 'Не удалось упаковать приложение.' }
    }
} finally { Pop-Location }
