"""
medina_look.py
The look of the "Khobbir" (الخُبِّيرْ = "the tales", NOT "the expert") series - version 2 (the first, gold-frame version read as decoration; this one is meant to frighten).

  colour     what a Moroccan street really looks like at night: sodium-lamp orange in the highlights, teal-black shadows, the rest drained;
             as the dread rises the orange dies and everything turns cold
  camera     a slight handheld sway, a streetlamp that buzzes and now and then gutters out, a vignette that closes in
  title      no frame, no ornament: a small blood-red label and the legend's name in heavy white Kufic (Diwan Kufi), over a darkened picture
  corner     one small unobtrusive label ("الخُبِّيرْ  ١") instead of a badge
  end card   almost black, the wordmark and a red bar - the question is added on top as a subtitle
  captions   (rules_video) white words, the spoken one in hot red, thick black outline

Palette: blood red (178,22,26) - sodium orange (255,150,50) - bone (235,230,220) - teal-black (8,14,16)
"""

import math
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

import horror_fx as hfx

W, H = hfx.W, hfx.H                                         # 720 x 1280 inside the effect pass
BLOOD, SODIUM, BONE, INK = (178, 22, 26), (255, 150, 50), (235, 230, 220), (8, 14, 16)
_SUP = "/System/Library/Fonts/Supplemental/"
_FONTS = {"kufi": [_SUP + "Diwan Kufi.ttc"], "kufi2": [_SUP + "KufiStandardGK.ttc"], "geeza": ["/System/Library/Fonts/GeezaPro.ttc"]}


def font(kind: str, size: int) -> ImageFont.FreeTypeFont:
    for p in _FONTS.get(kind, []) + _FONTS["geeza"]:
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    return ImageFont.load_default()


def arabic_digits(n: int, width: int = 1) -> str:
    return str(n).zfill(width).translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))


def frame_overlay(label: str, number: str) -> tuple[np.ndarray, np.ndarray]:
    """RGB + alpha (0..1) at 720x1280: a small label in the top corner, nothing else."""
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
    d.text((W - 38, 76), f"{label}  {number}", font=font("kufi2", 30), fill=BONE + (170,), anchor="rm", stroke_width=2, stroke_fill=(0, 0, 0, 200))
    d.rectangle([W - 38 - 46, 96, W - 38, 99], fill=BLOOD + (230,))
    a = np.asarray(im, dtype=np.float32)
    return a[..., :3], a[..., 3:] / 255.0


def card_image(label: str) -> np.ndarray:
    """The end card at 720x1280: nearly black, the wordmark, a red bar. The viewer question is added on top as a subtitle."""
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    r = np.hypot((xx - W / 2) / (W / 2), (yy - H * 0.42) / (H / 2))
    base = np.zeros((H, W, 3), np.float32) + np.array(INK, np.float32) * (1.4 - np.clip(r, 0, 1.2))[..., None]
    im = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8)).convert("RGBA"); d = ImageDraw.Draw(im)
    d.text((W // 2, 430), label, font=font("kufi2", 168), fill=BONE + (255,), anchor="mm")
    d.rectangle([W // 2 - 90, 585, W // 2 + 90, 593], fill=BLOOD + (255,))
    return np.asarray(im.convert("RGB"), dtype=np.float32)


# ---------------------------------------------------------------- the per-frame treatment
class Medina(hfx.Tape):
    def __init__(self, label: str, number: str, soft: bool = False, seed: int = 7):
        super().__init__(label, seed=seed, soft=soft)
        self.fr_rgb, self.fr_a = frame_overlay(label, number)
        self.card = card_image(label)
        self.flick_until = 0.0
        self.teal = np.array([-9.0, 3.0, 7.0], np.float32)             # added in the shadows
        self.sodium = np.array([1.14, 1.0, 0.80], np.float32)          # multiplied in the highlights
        self.cold = np.array([0.80, 0.97, 1.16], np.float32)           # the whole picture drifts toward this as the dread rises

    def frame(self, f: np.ndarray, t: float, k: float, fi: int) -> np.ndarray:
        lum = f.mean(axis=2, keepdims=True)
        f = lum + (f - lum) * (0.78 - 0.30 * k)                                   # drained
        m = np.clip(lum / 255.0, 0, 1)
        warm = max(0.0, 1.0 - 1.35 * k)                                           # the sodium orange dies as the dread rises
        f = f * (1 + (self.sodium - 1) * m * warm) + self.teal * (1 - m) * (0.6 + 0.8 * k)
        f = f * (1 + (self.cold - 1) * min(1.0, k * 1.1))
        f = (f - 128) * (1.12 + 0.20 * k) + 128 - 7
        sx = int(round(1.6 * math.sin(t * 1.3) + 0.9 * math.sin(t * 3.9 + 1)))     # handheld: the camera is held by someone breathing
        sy = int(round(1.4 * math.sin(t * 1.1 + 2) + 0.8 * math.sin(t * 4.3)))
        if sx or sy:
            f = np.roll(f, (sy, sx), axis=(0, 1))
        fl = 1 + 0.025 * self.rng.standard_normal() + 0.015 * math.sin(t * 9.0)     # a sodium lamp never burns steady
        if t > self.flick_until and self.rng.random() < 0.005 + 0.035 * k:         # it gutters, more often as it gets worse
            self.flick_until = t + self.rng.uniform(0.06, 0.2)
        if t < self.flick_until:
            fl *= 0.35 + 0.3 * self.rng.random()
        f = f * fl
        f = f + self.noise[fi % 6] * (4 + 10 * k) * self.grain
        f = f * (1 - (1 - self.vig) * (0.75 + 1.1 * k))
        f = f * (1 - self.fr_a) + self.fr_rgb * self.fr_a
        return np.clip(f, 0, 255)


# ---------------------------------------------------------------- the title picture
def poster(story: dict, image: Path, out: Path, W_: int = 1080, H_: int = 1920) -> Path:
    im = Image.open(image).convert("RGB")
    r = max(W_ / im.width, H_ / im.height)
    im = im.resize((int(im.width * r) + 1, int(im.height * r) + 1), Image.LANCZOS)
    im = im.crop(((im.width - W_) // 2, (im.height - H_) // 2, (im.width - W_) // 2 + W_, (im.height - H_) // 2 + H_)).convert("RGBA")
    shade = Image.new("RGBA", (W_, H_), (0, 0, 0, 0)); sd = ImageDraw.Draw(shade)
    for y in range(H_):
        a = int(235 * max(0, 1 - y / 1050) ** 1.2 + 120 * max(0, (y - (H_ - 500)) / 500) ** 1.3 + 60)
        sd.line([(0, y), (W_, y)], fill=(0, 4, 6, min(255, a)))
    im = Image.alpha_composite(im, shade)
    lay = Image.new("RGBA", (W_, H_), (0, 0, 0, 0)); d = ImageDraw.Draw(lay)
    lines = story.get("title_lines") or [story["title"]]
    d.text((W_ // 2, 360), lines[0], font=font("kufi2", 76), fill=BLOOD + (255,), anchor="mm", stroke_width=5, stroke_fill=(0, 0, 0, 230))
    if len(lines) > 1:
        f = font("kufi", 230)
        while f.getlength(lines[1]) > W_ - 140 and f.size > 70:
            f = font("kufi", f.size - 8)
        d.text((W_ // 2, 560), lines[1], font=f, fill=BONE + (255,), anchor="mm", stroke_width=6, stroke_fill=(0, 0, 0, 235))
    d.rectangle([W_ // 2 - 110, 735, W_ // 2 + 110, 744], fill=BLOOD + (255,))
    tag = story.get("poster_tag") or ""
    if tag:
        ft = font("geeza", 58)
        while ft.getlength(tag) > W_ - 220 and ft.size > 34:
            ft = font("geeza", ft.size - 4)
        d.text((W_ // 2, 830), tag, font=ft, fill=BONE + (215,), anchor="mm", stroke_width=4, stroke_fill=(0, 0, 0, 220))
    im = Image.alpha_composite(im, lay)
    im.convert("RGB").save(out)
    return out
