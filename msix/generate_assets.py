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

Outputs:

  Package logos (staged into the .msix by build_msix.bat):
    msix/assets/Square44x44Logo.png    44x44
    msix/assets/Square150x150Logo.png  150x150
    msix/assets/Wide310x150Logo.png    310x150 (square art centered)
    msix/assets/StoreLogo.png          50x50

  Partner Center Store-listing icons (browser upload on the listing page,
  NOT part of the package - Partner Center asks for an exact-size app
  icon):
    msix/listing/Listing1080x1080.png  1080x1080
    msix/listing/Listing2160x2160.png  2160x2160
"""

import os
import subprocess
import sys

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ASSETS = os.path.join(HERE, "assets")
LISTING = os.path.join(HERE, "listing")

BG = (7, 9, 13)  # zynk_gui.BG / manifest BackgroundColor #07090d

ICONS = [
    ("Square44x44Logo.png", 44, 44),
    ("Square150x150Logo.png", 150, 150),
    ("Wide310x150Logo.png", 310, 150),
    ("StoreLogo.png", 50, 50),
]

# Exact-size PNGs the Partner Center listing page requires.
LISTING_ICONS = [
    ("Listing1080x1080.png", 1080),
    ("Listing2160x2160.png", 2160),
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


def _listing_image(size):
    """Crisp native brand art at an arbitrary square size.

    Prefers make_icons.render(), which redraws the vector-style art with
    supersampling (its PWA icon saves run only under __main__, so the
    import has no side effects). Falls back to an upscale of the best
    available bitmap when the import fails.
    """
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    try:
        import make_icons
    except Exception:
        make_icons = None
    if make_icons is not None:
        # The default 4x supersampling would draw a 8640 px canvas pixel
        # by pixel in pure Python at 2160 px; 2x is still smooth and runs
        # about 4 times faster.
        make_icons.SS = 2
        return make_icons.render(size)
    img, _source = _source_image()
    return img.resize((size, size), Image.LANCZOS)


def main():
    pkg_missing = [
        name for name, _w, _h in ICONS
        if not os.path.isfile(os.path.join(ASSETS, name))
    ]
    list_missing = [
        name for name, _size in LISTING_ICONS
        if not os.path.isfile(os.path.join(LISTING, name))
    ]
    if not pkg_missing and not list_missing:
        print("Store assets are up to date:", ASSETS, "and", LISTING)
        return

    if pkg_missing:
        os.makedirs(ASSETS, exist_ok=True)
        img, source = _source_image()
        print(f"Using {source} as the icon source")
        for name, width, height in ICONS:
            if name not in pkg_missing:
                continue
            side = min(width, height)
            art = img.resize((side, side), Image.LANCZOS)
            canvas = Image.new("RGB", (width, height), BG)
            canvas.paste(art, ((width - side) // 2, (height - side) // 2), art)
            path = os.path.join(ASSETS, name)
            canvas.save(path, "PNG")
            print("saved", os.path.relpath(path, ROOT), canvas.size)

    if list_missing:
        os.makedirs(LISTING, exist_ok=True)
        # Render the largest size natively once, then downscale for any
        # smaller ones (2160 -> 1080 is a clean high-quality 2x step).
        wanted = sorted(
            {size for name, size in LISTING_ICONS if name in list_missing},
            reverse=True,
        )
        art = _listing_image(wanted[0])
        for name, size in LISTING_ICONS:
            if name not in list_missing:
                continue
            img = art if art.size == (size, size) else art.resize(
                (size, size), Image.LANCZOS
            )
            path = os.path.join(LISTING, name)
            img.save(path, "PNG")
            print("saved", os.path.relpath(path, ROOT), img.size)


if __name__ == "__main__":
    main()
