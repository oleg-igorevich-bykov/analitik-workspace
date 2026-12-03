param([switch]$Package)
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
    if ($Package) {
        & python -m PyInstaller --noconfirm --onedir --windowed --name 'AnalitikWorkspace' --add-data 'static;static' --add-data 'toolkit;toolkit' --add-data 'server/research.md;server' start.py
        if ($LASTEXITCODE -ne 0) { throw 'Не удалось упаковать приложение.' }
    }
} finally { Pop-Location }
