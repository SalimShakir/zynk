"""Generates version_info.txt (Windows exe metadata) from version.py."""
import os

from version import __version__

HERE = os.path.dirname(os.path.abspath(__file__))
parts = (__version__.split(".") + ["0", "0", "0", "0"])[:4]
try:
    nums = [int("".join(ch for ch in p if ch.isdigit()) or 0) for p in parts]
except ValueError:
    nums = [0, 0, 0, 0]
ver_tuple = ", ".join(str(n) for n in nums)

content = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers=({ver_tuple}),
    prodvers=({ver_tuple}),
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '040904B0',
        [
          StringStruct('CompanyName', 'Zynk'),
          StringStruct('FileDescription', 'Zynk - Phone gamepad receiver'),
          StringStruct('FileVersion', '{__version__}'),
          StringStruct('InternalName', 'Zynk'),
          StringStruct('OriginalFilename', 'Zynk.exe'),
          StringStruct('ProductName', 'Zynk'),
          StringStruct('ProductVersion', '{__version__}')
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"""

out = os.path.join(HERE, "version_info.txt")
with open(out, "w", encoding="utf-8") as f:
    f.write(content)
print(f"Created {out} (version {__version__})")
