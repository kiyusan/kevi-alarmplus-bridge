# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: 常駐版（--noconsole / コンソール非表示）bridge_server_bg.exe (--onefile)"""

a = Analysis(
    ['bridge_server.py'],
    pathex=['.'],
    binaries=[],
    datas=[('data/jma2001.json.gz', 'data')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'unittest', 'test', 'pydoc', 'doctest'],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='bridge_server_bg',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
