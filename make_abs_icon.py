"""
make_abs_icon.py - build the Windows icon for USB4000_abs_gui.py

An absorbance band over a flat baseline: a filled shape rather than a thin
line, because a 1-pixel curve disappears at 16x16. Run this to regenerate
abs_icon.ico after changing the colours.

    python make_abs_icon.py
"""
import math
from PIL import Image, ImageDraw

SIZE = 256
BG = (14, 36, 57, 255)          # deep navy
PEAK = (53, 196, 240, 255)      # cyan
PEAK2 = (255, 183, 77, 255)     # amber shoulder
BASE = (233, 240, 247, 255)     # baseline / axis


def gaussian(x, centre, sigma, height):
    return height * math.exp(-0.5 * ((x - centre) / sigma) ** 2)


def draw_icon(variant="two_band"):
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, SIZE - 1, SIZE - 1], radius=46, fill=BG)

    baseline_y = 196
    left, right = 30, SIZE - 30

    def band(centre, sigma, height, colour):
        pts = [(left, baseline_y)]
        for x in range(left, right + 1):
            pts.append((x, baseline_y - gaussian(x, centre, sigma, height)))
        pts.append((right, baseline_y))
        d.polygon(pts, fill=colour)

    if variant == "two_band":
        band(96, 20, 62, PEAK2)
        band(158, 26, 118, PEAK)
    else:
        band(128, 30, 126, PEAK)

    # baseline, thick enough to survive the downscale
    d.rectangle([left - 6, baseline_y, right + 6, baseline_y + 9], fill=BASE)
    return img


def main():
    master = draw_icon("two_band")
    master.save("abs_icon_256.png")
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    master.save("abs_icon.ico", sizes=sizes)

    # contact sheet so the small sizes can be checked by eye
    sheet = Image.new("RGBA", (420, 300), (250, 250, 250, 255))
    x = 10
    for s in (16, 24, 32, 48, 64, 128):
        thumb = master.resize((s, s), Image.LANCZOS)
        sheet.paste(thumb, (x, 150 - s // 2), thumb)
        x += s + 14
    one = draw_icon("one_band").resize((128, 128), Image.LANCZOS)
    sheet.paste(one, (270, 20), one)
    sheet.save("abs_icon_preview.png")
    print("wrote abs_icon.ico, abs_icon_256.png, abs_icon_preview.png")


if __name__ == "__main__":
    main()
