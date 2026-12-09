"""Draw the PodBridge icon (an iPod nano 7th generation) and write every size that's used.

    python tools/make_icon.py

Writes podbridge/ui/icon.ico (tray + favicon), podbridge/ui/icon-512.png and assets/discord-512.png.
Needs Pillow only. Everything is drawn at 4x and scaled down, for smooth edges.
"""
from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parent.parent
SS = 4          # supersampling


def vgrad(w, h, top, bottom):
    g = Image.new("RGBA", (1, h))
    for y in range(h):
        t = y / max(1, h - 1)
        g.putpixel((0, y), tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)) + (255,))
    return g.resize((w, h))


def rr_mask(size, box, r):
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle(box, radius=r, fill=255)
    return m


def nano(size=512) -> Image.Image:
    """The nano, filling a size x size transparent canvas (it's tall, so it's centred horizontally)."""
    W = size * SS
    s = W / 512
    P = lambda v: int(v * s)
    im = Image.new("RGBA", (W, W), (0, 0, 0, 0))

    bx0, by0, bx1, by1 = P(136), P(14), P(376), P(498)           # aluminium body
    # soft shadow
    sh = Image.new("L", (W, W), 0)
    ImageDraw.Draw(sh).rounded_rectangle((bx0 + P(4), by0 + P(10), bx1 + P(4), by1 + P(10)), radius=P(52), fill=150)
    sh = sh.filter(ImageFilter.GaussianBlur(P(9)))
    im.paste(Image.new("RGBA", (W, W), (0, 0, 0, 255)), (0, 0), sh)

    body = vgrad(W, W, (140, 196, 255), (38, 104, 206))
    im.paste(body, (0, 0), rr_mask((W, W), (bx0, by0, bx1, by1), P(52)))
    # anodised edge: a lighter rim
    rim = Image.new("L", (W, W), 0)
    d = ImageDraw.Draw(rim)
    d.rounded_rectangle((bx0, by0, bx1, by1), radius=P(52), outline=255, width=P(3))
    im.paste(Image.new("RGBA", (W, W), (222, 240, 255, 255)), (0, 0), rim.point(lambda v: v * 0.8))

    # black glass front
    gx0, gy0, gx1, gy1 = bx0 + P(13), by0 + P(13), bx1 - P(13), by1 - P(13)
    im.paste(Image.new("RGBA", (W, W), (12, 12, 16, 255)), (0, 0), rr_mask((W, W), (gx0, gy0, gx1, gy1), P(40)))

    # screen with the home-screen wallpaper
    sx0, sy0, sx1, sy1 = gx0 + P(10), gy0 + P(14), gx1 - P(10), by0 + P(372)
    scr = vgrad(W, W, (60, 120, 230), (18, 28, 92))
    im.paste(scr, (0, 0), rr_mask((W, W), (sx0, sy0, sx1, sy1), P(14)))
    d = ImageDraw.Draw(im)
    over = Image.new("RGBA", (W, W), (0, 0, 0, 0))                                  # translucent parts
    od = ImageDraw.Draw(over)
    od.rectangle((sx0, sy0 + P(2), sx1, sy0 + P(20)), fill=(0, 0, 0, 90))           # status bar
    om = rr_mask((W, W), (sx0, sy0, sx1, sy1), P(14))
    over.putalpha(ImageChops.multiply(over.getchannel("A"), om))
    im.alpha_composite(over)
    over = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    od = ImageDraw.Draw(over)
    # app icons: 3 columns x 4 rows
    cols = [(255, 112, 80), (255, 190, 60), (90, 200, 120), (70, 170, 255), (190, 110, 240), (250, 90, 150),
            (120, 220, 220), (240, 240, 245), (255, 150, 60), (110, 130, 255), (160, 220, 90), (230, 80, 80)]
    cw = (sx1 - sx0)
    cell = cw / 3
    ic = int(cell * 0.62)
    for i, c in enumerate(cols):
        r, k = divmod(i, 3)
        x = int(sx0 + cell * k + (cell - ic) / 2)
        y = int(sy0 + P(34) + r * (ic + P(17)))
        d.rounded_rectangle((x, y, x + ic, y + ic), radius=int(ic * 0.24), fill=c + (255,))
        od.rounded_rectangle((x, y, x + ic, y + ic // 2), radius=int(ic * 0.24), fill=(255, 255, 255, 46))   # gloss
    im.alpha_composite(over)
    d = ImageDraw.Draw(im)

    # home button
    cx, cy, hb = (bx0 + bx1) // 2, by1 - P(60), P(23)
    d.rounded_rectangle((cx - hb, cy - hb, cx + hb, cy + hb), radius=P(10), outline=(205, 208, 216, 255), width=P(3))

    # glass reflection across the top-left
    gl = Image.new("L", (W, W), 0)
    ImageDraw.Draw(gl).polygon([(gx0, gy0), (gx1, gy0), (gx0, gy0 + P(230))], fill=34)
    gl = ImageChops.multiply(gl, rr_mask((W, W), (gx0, gy0, gx1, gy1), P(40)))
    im.paste(Image.new("RGBA", (W, W), (255, 255, 255, 255)), (0, 0), gl)

    return im.resize((size, size), Image.LANCZOS)


def discord(size=512) -> Image.Image:
    """The nano on a rounded-square backdrop that survives Discord's circular crop."""
    bg = vgrad(size, size, (34, 52, 112), (10, 16, 44))
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(bg, (0, 0), rr_mask((size, size), (0, 0, size - 1, size - 1), int(size * 0.2)))
    n = nano(int(size * 0.86))
    out.alpha_composite(n, ((size - n.width) // 2, (size - n.height) // 2))
    return out


def main():
    big = nano(512)
    ui = ROOT / "podbridge" / "ui"
    big.save(ui / "icon-512.png")
    # the nano is tall: crop to its box so it fills the small sizes better
    box = big.getbbox()
    side = max(box[2] - box[0], box[3] - box[1])
    sq = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    sq.alpha_composite(big.crop(box), ((side - (box[2] - box[0])) // 2, 0))
    sq.save(ui / "icon.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    (ROOT / "assets").mkdir(exist_ok=True)
    discord(512).save(ROOT / "assets" / "discord-512.png")
    print("wrote", ui / "icon.ico", ui / "icon-512.png", ROOT / "assets" / "discord-512.png")


if __name__ == "__main__":
    main()
