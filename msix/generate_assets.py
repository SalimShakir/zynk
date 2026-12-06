"""Generate the Microsoft Store PNG icons into msix/assets.

Run by msix/build_msix.bat, or manually with:
    python msix/generate_assets.py

The script is idempotent: when all four assets already exist it does
nothing, so build_msix.bat effectively only runs the generation when the
assets are missing.

Source image (first available wins):
  1. zynk.ico - the exe icon built from make_icons.py art by
     make_exe_icon.py (Pillow reads its largest 256 px frame).
  2. icons/icon-512.png - drawn fresh by running make_icons.py.

Outputs (all opaque PNG on the app's dark background, matching the
BackgroundColor="#07090d" in msix/AppxManifest.xml):
  msix/assets/Square44x44Logo.png    44x44
  msix/assets/Square150x150Logo.png  150x150
  msix/assets/Wide310x150Logo.png    310x150 (square art centered)
  msix/assets/StoreLogo.png          50x50
"""

import os
import subprocess
import sys

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ASSETS = os.path.join(HERE, "assets")

BG = (7, 9, 13)  # zynk_gui.BG / manifest BackgroundColor #07090d

ICONS = [
    ("Square44x44Logo.png", 44, 44),
    ("Square150x150Logo.png", 150, 150),
    ("Wide310x150Logo.png", 310, 150),
    ("StoreLogo.png", 50, 50),
]


def _source_image():
    """Return (image, description) for the best available icon source."""
    ico = os.path.join(ROOT, "zynk.ico")
    if os.path.isfile(ico):
        try:
            # Pillow opens the largest frame of a multi-size .ico.
            return Image.open(ico).convert("RGBA"), "zynk.ico"
        except Exception as exc:
            print(f"[!] Could not read {ico}: {exc}")

    png = os.path.join(ROOT, "icons", "icon-512.png")
    if not os.path.isfile(png):
        print("Drawing the master icon with make_icons.py...")
        subprocess.run(
            [sys.executable, os.path.join(ROOT, "make_icons.py")], check=True
        )
    if os.path.isfile(png):
        return Image.open(png).convert("RGBA"), "icons/icon-512.png"

    raise SystemExit(
        "No usable icon source found. Run make_exe_icon.py (or make_icons.py) first."
    )


def main():
    if all(os.path.isfile(os.path.join(ASSETS, name)) for name, _w, _h in ICONS):
        print("Store assets are up to date:", ASSETS)
        return

    os.makedirs(ASSETS, exist_ok=True)
    img, source = _source_image()
    print(f"Using {source} as the icon source")
    for name, width, height in ICONS:
        side = min(width, height)
        art = img.resize((side, side), Image.LANCZOS)
        canvas = Image.new("RGB", (width, height), BG)
        canvas.paste(art, ((width - side) // 2, (height - side) // 2), art)
        path = os.path.join(ASSETS, name)
        canvas.save(path, "PNG")
        print("saved", os.path.relpath(path, ROOT), canvas.size)


if __name__ == "__main__":
    main()
