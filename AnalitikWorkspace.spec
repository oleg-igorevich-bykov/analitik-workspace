# -*- mode: python ; coding: utf-8 -*-

import argparse
import json
from pathlib import Path

from PyInstaller.utils.hooks import collect_delvewheel_libs_directory, copy_metadata

parser = argparse.ArgumentParser()
parser.add_argument('--desktop-backend', action='store_true')
options = parser.parse_args()
name = 'AnalitikWorkspaceServer' if options.desktop_backend else 'AnalitikWorkspace'

resource_dir = Path('resources/pii')
resource_manifest = json.loads((resource_dir / 'manifest.json').read_text(encoding='utf-8'))
datas = [('static', 'static'), ('toolkit', 'toolkit')]
for filename in ['manifest.json', 'LICENSES.md', *(item['path'] for item in resource_manifest['assets'])]:
    source = resource_dir / filename
    datas.append((str(source), str(source.parent)))
for package in ('tesserocr', 'slovnet', 'navec'):
    datas += copy_metadata(package)
datas, binaries = collect_delvewheel_libs_directory('tesserocr', datas=datas)


a = Analysis(
    ['start.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=name,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    icon='web/src/assets/app.ico',
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name=name,
)
