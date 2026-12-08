"""Generates the PWA icons into ./icons (run: python make_icons.py)."""
from PIL import Image, ImageDraw, ImageFilter, ImageChops
import math
import os

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "icons")
os.makedirs(OUT, exist_ok=True)

ACCENT = (52, 211, 153)
SS = 4  # supersampling for smooth edges


def render(size, maskable=False):
    S = size * SS
    img = Image.new("RGB", (S, S), (7, 9, 13))
    px = img.load()
    # soft diagonal gradient background
    for y in range(S):
        for x in range(S):
            t = (x + y) / (2 * S)
            px[x, y] = (int(11 + 12 * t), int(14 + 14 * t), int(20 + 22 * t))

    # accent glow
    glow = Image.new("RGB", (S, S), (0, 0, 0))
    gd = ImageDraw.Draw(glow)
    c = S // 2
    gd.ellipse([c - S * 0.30, c - S * 0.30, c + S * 0.30, c + S * 0.30], fill=tuple(int(v * 0.40) for v in ACCENT))
    glow = glow.filter(ImageFilter.GaussianBlur(S * 0.10))
    img = ImageChops.add(img, glow)

    d = ImageDraw.Draw(img)
    scale = 0.78 if maskable else 1.0  # keep content inside the maskable safe zone
    R = S * 0.30 * scale
    w = max(2, int(S * 0.045 * scale))
    # two orbit arcs (gyro motif)
    box = [c - R, c - R, c + R, c + R]
    d.arc(box, start=205, end=335, fill=ACCENT, width=w)
    d.arc(box, start=25, end=155, fill=ACCENT, width=w)
    # arrow heads
    for ang in (335, 155):
        a = math.radians(ang)
        tx, ty = c + R * math.cos(a), c + R * math.sin(a)
        tang = a + math.pi / 2
        L = S * 0.07 * scale
        p1 = (tx, ty)
        p2 = (tx - L * math.cos(tang) + L * 0.7 * math.cos(a), ty - L * math.sin(tang) + L * 0.7 * math.sin(a))
        p3 = (tx - L * math.cos(tang) - L * 0.7 * math.cos(a), ty - L * math.sin(tang) - L * 0.7 * math.sin(a))
        d.polygon([p1, p2, p3], fill=ACCENT)
    # center dot
    r = S * 0.065 * scale
    d.ellipse([c - r, c - r, c + r, c + r], fill=(243, 245, 249))
    return img.resize((size, size), Image.LANCZOS)


def save(img, name):
    img.save(os.path.join(OUT, name), "PNG")
    print("saved", name, img.size)


if __name__ == "__main__":
    save(render(180), "icon-180.png")          # iOS home screen (opaque square; iOS rounds it)
    save(render(192), "icon-192.png")
    save(render(512), "icon-512.png")
    save(render(512, maskable=True), "icon-maskable-512.png")
