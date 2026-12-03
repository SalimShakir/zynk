# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the standalone aiortc / DataChannel spike.

Deliberately a --onedir, console build. It is a packaging feasibility test,
not the production Zynk spec. Build with:

    pyinstaller --noconfirm --clean spike/webrtc_spike.spec
"""

import os

from PyInstaller.utils.hooks import collect_all

datas = []
binaries = []
hiddenimports = []

# These packages carry the native pieces that PyInstaller can miss:
# av -> FFmpeg DLLs, pylibsrtp -> libsrtp, google_crc32c -> compiled extension.
for package in ("aiortc", "aioice", "av", "pylibsrtp", "google_crc32c"):
    pkg_datas, pkg_binaries, pkg_hiddenimports = collect_all(package)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hiddenimports

hiddenimports += [
    "aiortc.rtcdatachannel",
    "aiortc.rtcicetransport",
    "aiortc.rtcpeerconnection",
    "aioice.ice",
    "aioice.stun",
    "av",
    "pylibsrtp",
]

a = Analysis(
    [os.path.join(SPECPATH, "test_webrtc_build.py")],
    pathex=[SPECPATH],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["unittest", "pydoc_data", "tkinter"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ZynkWebRTCSpike",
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
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="ZynkWebRTCSpike",
)
