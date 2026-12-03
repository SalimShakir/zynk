# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build definition for Zynk (folder build + installer payload)."""

from PyInstaller.utils.hooks import collect_data_files

datas = [
    ("index.html", "."),
    ("manifest.json", "."),
    ("jsqr.min.js", "."),
    ("icons", "icons"),
    ("zynk.ico", "."),
]

# vgamepad loads ViGEmClient.dll by path and ships the ViGEmBus driver MSI.
datas += collect_data_files("vgamepad", includes=["**/*.dll", "**/*.msi"])

a = Analysis(
    ["zynk.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "zynk_server",
        "zynk_gui",
        "updater",
        "version",
        "qrcode.image.pil",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["unittest", "pydoc_data"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

# Normal desktop app: no console window.
exe_gui = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Zynk",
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
    icon="zynk.ico",
    version="version_info.txt",
)

# Troubleshooting build: shows the URL/PIN/QR in a console window.
exe_console = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Zynk-Console",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon="zynk.ico",
    version="version_info.txt",
)

coll = COLLECT(
    exe_gui,
    exe_console,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Zynk",
)
