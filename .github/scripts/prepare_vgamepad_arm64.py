"""Prepare the installed vgamepad package for native Windows ARM64.

vgamepad hard-codes ``win/vigem/client/x64/ViGEmClient.dll`` (or x86) and only
ships x64/x86 binaries. Native Windows ARM64 needs three things:

* an ARM64 ``ViGEmClient.dll`` built from nefarius/ViGEmClient,
* the v1.22.0 universal ViGEmBus installer (it contains the signed ARM64
  kernel driver),
* a ctypes loader that selects the ``arm64`` folder.

Run this on a Windows ARM64 machine after ``pip install vgamepad`` and before
PyInstaller. In CI the workflow builds the DLL with CMake and passes it here.
"""

import argparse
import importlib.util
import re
import shutil
import struct
import sys
import urllib.request
from pathlib import Path

VIGEMBUS_VERSION = "1.22.0"
VIGEMBUS_ASSET = "ViGEmBus_1.22.0_x64_x86_arm64.exe"
VIGEMBUS_URL = (
    "https://github.com/nefarius/ViGEmBus/releases/download/"
    f"v{VIGEMBUS_VERSION}/{VIGEMBUS_ASSET}"
)

PE_MACHINES = {
    0x014C: "x86",
    0x8664: "x64",
    0xAA64: "arm64",
}

# vgamepad 0.2.0 / win/vigem_client.py. Older releases use the same block.
ARCH_BLOCK = re.compile(
    r"if platform\.architecture\(\)\[0\] == ['\"]64bit['\"]:\s*\n"
    r"\s*arch = ['\"]x64['\"]\s*\n"
    r"else:\s*\n"
    r"\s*arch = ['\"]x86['\"]"
)

ARCH_REPLACEMENT = '''_machine = platform.machine().lower()
if _machine in ("arm64", "aarch64"):
    arch = "arm64"
elif platform.architecture()[0] == "64bit":
    arch = "x64"
else:
    arch = "x86"'''


def find_package_dir(explicit):
    if explicit:
        path = Path(explicit).resolve()
    else:
        spec = importlib.util.find_spec("vgamepad")
        if spec is None or not spec.submodule_search_locations:
            sys.exit("vgamepad is not installed; run pip install vgamepad first")
        path = Path(list(spec.submodule_search_locations)[0]).resolve()
    if not (path / "win").is_dir():
        sys.exit(f"{path} does not look like a vgamepad package")
    return path


def pe_machine(path):
    with open(path, "rb") as handle:
        dos = handle.read(0x40)
        if len(dos) < 0x40 or dos[:2] != b"MZ":
            return None
        handle.seek(struct.unpack_from("<I", dos, 0x3C)[0])
        pe = handle.read(6)
    if len(pe) < 6 or pe[:4] != b"PE\0\0":
        return None
    return PE_MACHINES.get(struct.unpack_from("<H", pe, 4)[0])


def download(url, destination):
    print(f"Downloading {url}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(url, timeout=180) as response:
        with open(destination, "wb") as handle:
            shutil.copyfileobj(response, handle)


def patch_loaders(package):
    loaders = [
        path
        for path in (package / "win").rglob("*.py")
        if "pathClient" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    if not loaders:
        sys.exit("could not find vgamepad's ViGEmClient loader")

    for loader in loaders:
        text = loader.read_text(encoding="utf-8")
        if "_machine = platform.machine().lower()" in text:
            print(f"{loader}: already ARM64-aware")
            continue
        patched, count = ARCH_BLOCK.subn(ARCH_REPLACEMENT, text)
        if count != 1:
            sys.exit(f"{loader}: unexpected loader layout; cannot patch architecture check")
        compile(patched, str(loader), "exec")
        loader.write_text(patched, encoding="utf-8")
        print(f"{loader}: loader now selects arm64 on ARM64 Windows")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dll", required=True, help="ARM64 ViGEmClient.dll")
    parser.add_argument(
        "--installer",
        help=f"local copy of {VIGEMBUS_ASSET} (downloaded when omitted)",
    )
    parser.add_argument("--vgamepad", help="path to the installed vgamepad package")
    args = parser.parse_args()

    dll = Path(args.dll).resolve()
    machine = pe_machine(dll)
    if machine != "arm64":
        sys.exit(f"{dll} is {machine or 'not a PE DLL'}, expected an ARM64 DLL")

    package = find_package_dir(args.vgamepad)

    dll_destination = package / "win" / "vigem" / "client" / "arm64" / "ViGEmClient.dll"
    dll_destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(dll, dll_destination)
    print(f"Installed {dll_destination}")

    installer_destination = (
        package / "win" / "vigem" / "install" / "arm64" / VIGEMBUS_ASSET
    )
    if args.installer:
        shutil.copy2(Path(args.installer).resolve(), installer_destination)
    elif not installer_destination.is_file():
        download(VIGEMBUS_URL, installer_destination)
    else:
        print(f"Reusing {installer_destination}")

    patch_loaders(package)
    print("vgamepad is ready for native Windows ARM64")


if __name__ == "__main__":
    main()
