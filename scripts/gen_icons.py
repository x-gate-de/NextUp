# scripts/gen_icons.py — Generate the app icons (PWA/iOS) from the NextUp brand mark.
#
# Part of NextUp — SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 X-GATE
#
# Draws a rounded square in the brand color with an ascending double chevron.
# Usage: ./venv/bin/python -m scripts.gen_icons  (Pillow required)
#   Writes icon-180/192/512.png to src/web/static/.

import os

from PIL import Image, ImageDraw

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src", "web", "static")
BG = (37, 99, 235)  # #2563eb (inbox blue, design-system primary)


def chevron(draw, size, apex_y, alpha):
    hs = size * 0.24
    drop = hs * 0.62
    cx = size / 2.0
    w = max(2, round(size * 0.085))
    draw.line(
        [(cx - hs, apex_y + drop), (cx, apex_y), (cx + hs, apex_y + drop)],
        fill=(255, 255, 255, alpha), width=w, joint="curve",
    )


def make(size, path):
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # Full-bleed rounded square; iOS rounds it further.
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=int(size * 0.22), fill=BG + (255,))
    chevron(d, size, size * 0.40, 255)   # top chevron, opaque
    chevron(d, size, size * 0.56, 120)   # bottom chevron, dimmed
    img.save(path)
    print("written:", path)


if __name__ == "__main__":
    for s in (180, 192, 512):
        make(s, os.path.join(OUT, "icon-%d.png" % s))
