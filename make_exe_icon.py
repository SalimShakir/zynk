"""Builds zynk.ico (Windows exe icon) from icons/icon-512.png."""
import os

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "icons", "icon-512.png")
OUT = os.path.join(HERE, "zynk.ico")

img = Image.open(SRC).convert("RGBA")
img.save(
    OUT,
    format="ICO",
    sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
)
print(f"Created {OUT}")
