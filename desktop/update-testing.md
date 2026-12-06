# Проверка обновления Desktop на локальных пакетах

Нужны Windows, WebView2 Runtime, SDK WebView2, Node.js с поддержкой WebSocket и Python из окружения сборки с зависимостями из `requirements.txt` и PyInstaller. Выполняйте команды из корня проекта. Для пакетов используйте новый каталог и отдельный тестовый ключ. Клиент из пакета запускается с изолированным профилем Windows.

```powershell
$python = (Resolve-Path 'build/package-venv/Scripts/python.exe').Path
$checks = 'build/stream-update-check'
New-Item -ItemType Directory -Path $checks -Force | Out-Null
pwsh -File build.ps1 -DesktopBackend -Python $python
pwsh -File desktop/package.ps1 -WebViewSdk build/webview2-sdk -Backend dist/AnalitikWorkspaceServer -Output "$checks/old" -Version 91.0.1 -SigningKey "$checks/test.dpapi" -UpdateTest
pwsh -File desktop/package.ps1 -WebViewSdk build/webview2-sdk -Backend dist/AnalitikWorkspaceServer -Output "$checks/next" -Version 91.0.2 -SigningKey "$checks/test.dpapi" -UpdateTest
Copy-Item -LiteralPath 'dist/AnalitikWorkspaceServer' -Destination "$checks/broken-backend" -Recurse
[IO.File]::WriteAllText((Join-Path (Resolve-Path "$checks/broken-backend") 'AnalitikWorkspaceServer.exe'), 'Unstartable test backend')
pwsh -File desktop/package.ps1 -WebViewSdk build/webview2-sdk -Backend "$checks/broken-backend" -Output "$checks/broken" -Version 91.0.3 -SigningKey "$checks/test.dpapi" -UpdateTest
pwsh -File desktop/package.ps1 -WebViewSdk build/webview2-sdk -Backend dist/AnalitikWorkspaceServer -Output "$checks/fixed" -Version 91.0.4 -SigningKey "$checks/test.dpapi" -UpdateTest
```

`check-update.cjs` поднимает локальный источник подписанных пакетов и проверяет реальное окно WebView2, версию сервера и файлы активации. Каждый прогон создаёт отдельный профиль в каталоге пакетов. В автоматической проверке интервал сокращён до 1500 мс через `ANALITIK_UPDATE_TEST_INTERVAL_MS`. Обычная сборка проверяет выпуски каждые 30 минут и использует GitHub.

## Холодный запуск

```powershell
node desktop/check-update.cjs cold $checks $python
node desktop/check-update.cjs no-update $checks $python
node desktop/check-update.cjs offline $checks $python
node desktop/check-update.cjs offline-ready $checks $python
```

При доступном подписанном обновлении первое рабочее окно показывает 91.0.2. Старое окно не появляется во время загрузки. При равной версии или отключённом источнике открывается 91.0.1. Сценарий `offline-ready` подготавливает пакет, выключает источник, закрывает приложение и проверяет автоматическую активацию 91.0.2 при следующем запуске.

## Обновление во время работы

```powershell
node desktop/check-update.cjs background $checks $python
```

Сценарий начинает с выпуска 91.0.1, открывает чат с локальной тестовой моделью и скрывает окно в трей. Источник переключается на 91.0.2. Повторный запуск восстанавливает существующее окно. В окне меняется ход загрузки, а после проверки сразу видна кнопка «Перезапустить для обновления». Пока модель отвечает, кнопка недоступна, а сервер возвращает 409 при попытке перезапуска. После продолжения ответа перезапуск активирует 91.0.2 и сохраняет профиль модели.

## Ошибки и откат

```powershell
node desktop/check-update.cjs disconnect $checks $python
node desktop/check-update.cjs archive $checks $python
node desktop/check-update.cjs signature $checks $python
node desktop/check-update.cjs rollback $checks $python
node desktop/check-update.cjs rollback-recovery $checks $python
```

Ошибки загрузки, SHA-256 и подписи оставляют 91.0.1 доступной. При неудачном старте подписанной 91.0.3 клиент возвращает 91.0.1 и показывает причину. Та же сборка автоматически не загружается повторно. После переключения источника на 91.0.4 периодическая проверка готовит исправленный выпуск.

Для ручной проверки запустите источник и клиент в разных терминалах с теми же каталогами.

```powershell
& $python desktop/update-fixture.py "$checks/next" v91.0.2 --chunk-delay 0.04
```

```powershell
$env:LOCALAPPDATA = Join-Path $PWD "$checks/manual-profile"
$env:ANALITIK_UPDATE_TEST_FEED = 'http://127.0.0.1:8765/releases/latest'
$env:ANALITIK_UPDATE_TEST_INTERVAL_MS = '3000'
& (Join-Path $PWD "$checks/old/AnalitikWorkspace/AnalitikWorkspace.exe")
```

Для фонового сценария сначала раздавайте `old` с тегом `v91.0.1`, затем остановите источник и начните раздавать `next` на том же порту. С `--fault unknown-size` проверка загрузки показывает полученный объём. После ошибок `disconnect`, `archive` или `signature` запустите источник без сбоя, раскройте сведения и нажмите «Повторить». Используйте тот же тег, который передан упаковщику в `-ReleaseTag` (по умолчанию `v<версия>`).

После установки ссылка «Что нового» отображается 60 секунд видимого окна и указывает на точный тег установленного выпуска. Для проверки распаковки из подписанного архива можно изменить файл в подготовленной папке `DesktopReleases/prepared/AnalitikWorkspace` и затем выполнить установку. Приложение извлекает файл из подписанного ZIP. Если изменить сам ZIP после подготовки, клиент оставит установленную версию.
