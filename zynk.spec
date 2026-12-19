# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller build definition for Zynk (folder build + installer payload).

Portable across Windows, Linux and macOS. On macOS the COLLECT output is
wrapped in a .app bundle; on Windows it is the Inno Setup payload.
"""

import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [
    # NOTE: ./certs/ is deliberately NOT bundled — per-user Let's Encrypt
    # certificates are issued at runtime into %LOCALAPPDATA%/Zynk/certs.
    ("index.html", "."),
    ("manifest.json", "."),
    ("jsqr.min.js", "."),
    ("sw.js", "."),
    ("icons", "icons"),
]

hiddenimports = [
    "server",
    "zynk_gui",
    "updater",
    "version",
    "qrcode.image.pil",
    # The feature plane (M2/M2.5). server.py imports it, but every
    # submodule is listed here explicitly so a missing one fails at build
    # time rather than at runtime in a packaged build.
    "features",
    "features.registry",
    "features.capabilities",
    "features.approvals",
    "features.audit",
    "features.bus",
    "features.errors",
    "features.results",
    "features.windows",
    "features.controls",
    "features.audio",
    "features.display",
    "features.clipboard_sync",
    "features.push",
    "features.notifications",
    "features.transfer",
    # The activity sources (M5). The OpenCode source is read-only and
    # only reaches the local service, but a packaged build must be able
    # to find it.
    "features.sources",
    "features.sources.opencode",
    # Per-user Let's Encrypt issuance in server.py (acme + cryptography).
    "acme",
    "acme.challenges",
    "acme.client",
    "acme.crypto_util",
    "acme.errors",
    "acme.jws",
    "acme.messages",
    "cryptography",
    "cryptography.hazmat.primitives.asymmetric.ec",
    "cryptography.hazmat.primitives.asymmetric.rsa",
    "cryptography.hazmat.primitives.serialization",
    "cryptography.x509",
    "josepy",
]

if sys.platform == "win32":
    datas.append(("zynk.ico", "."))
    # vgamepad loads ViGEmClient.dll by path and ships the ViGEmBus driver
    # installer. Windows ARM64 gets an arm64 client DLL and the v1.22.0
    # universal installer added by the build workflow.
    # ZYNK_MSIX_BUILD=1 (set by msix/build_msix.bat) ships only the client
    # DLL: the Microsoft Store package never carries the driver installer,
    # and the app links to the ViGEmBus releases page instead.
    try:
        if os.environ.get("ZYNK_MSIX_BUILD", "").strip() == "1":
            datas += collect_data_files("vgamepad", includes=["**/*.dll"])
        else:
            datas += collect_data_files(
                "vgamepad", includes=["**/*.dll", "**/*.msi", "**/*.exe"]
            )
    except Exception:
        pass
    # Optional Now Playing (SMTC) projections: imported dynamically by
    # server.py, so static analysis cannot see them. Without the packages
    # installed, PyInstaller just warns and the exe keeps the clean
    # media-buttons-only fallback. winrt-runtime's own hook collects the
    # projection tables and the native runtime once these are named.
    hiddenimports += ["winrt.windows.media.control", "winrt.windows.storage.streams"]
else:
    # Native keyboard/mouse backend on Linux and macOS.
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
    icon=icon,
    version=version,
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
    icon=icon,
    version=version,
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

if sys.platform == "darwin":
    app = BUNDLE(
        coll,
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
