# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller definition for the portable single-file Zynk.exe (GUI)."""

from PyInstaller.utils.hooks import collect_data_files

datas = [
    ("index.html", "."),
    ("manifest.json", "."),
    ("jsqr.min.js", "."),
    ("icons", "icons"),
    ("zynk.ico", "."),
]
datas += collect_data_files("vgamepad", includes=["**/*.dll", "**/*.msi"])

a = Analysis(
    ["zynk.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=["zynk_server", "zynk_gui", "updater", "version", "qrcode.image.pil"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["unittest", "pydoc_data"],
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
