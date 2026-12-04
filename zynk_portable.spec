# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller definition for the portable single-file Zynk (GUI)."""

import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [
    ("index.html", "."),
    ("manifest.json", "."),
    ("jsqr.min.js", "."),
    ("icons", "icons"),
]
hiddenimports = ["server", "zynk_gui", "updater", "version", "qrcode.image.pil"]

if sys.platform == "win32":
    datas.append(("zynk.ico", "."))
    try:
        datas += collect_data_files("vgamepad", includes=["**/*.dll", "**/*.msi", "**/*.exe"])
    except Exception:
        pass
else:
    try:
        hiddenimports += collect_submodules("pynput")
    except Exception:
        pass

icon = None
version = None
if sys.platform == "win32":
    icon = "zynk.ico"
    version = "version_info.txt"
elif sys.platform == "darwin" and os.path.exists("zynk.icns"):
    icon = "zynk.icns"

a = Analysis(
    ["zynk.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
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
    icon=icon,
    version=version,
)

if sys.platform == "darwin":
    app = BUNDLE(
        exe,
        name="Zynk.app",
        icon=icon,
        bundle_identifier="com.zynk.receiver",
        info_plist={
            "CFBundleName": "Zynk",
            "CFBundleDisplayName": "Zynk Receiver",
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
        },
    )
