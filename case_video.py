"""
case_video.py - a true-case video: English narration (edge-tts, or your own narration.mp3), Moroccan-Darija subtitles burned in.

    venv/bin/python case_video.py stories/fbi-files/episodes/dbcooper [--no-voice-cache]

The episode folder holds case.json:
  title_en, title_ar, series_ar, voice, rate, credit
  scenes: [{image, kind: "doc" | "photo", en: narration (or voice_text: the spoken text when it differs), ar: the subtitle, closing?}]
A "doc" is a real document or sketch (public-domain FBI material): it is shown whole, on a dark desk, with a slow push-in.
A "photo" fills the screen. Darija is drawn with PIL (raqm shapes Arabic properly), one short phrase at a time, timed to the English voice.
If narration.mp3 exists in the folder it is used instead of the synthetic voice, and every scene is timed from its lines in order
(narration_file.align does the matching), so you can record the English in ElevenLabs and drop it in.
"""
import asyncio
import json
import subprocess
import sys
from pathlib import Path

import edge_tts
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import story_video as sv

W, H, FPS = 1080, 1920, 30
BONE, GOLD = (240, 234, 222), (255, 196, 64)
ARABIC_FONT = "/System/Library/Fonts/Supplemental/Arial Bold.ttf"      # draws Arabic AND Latin letters / digits (Geeza Pro shows boxes for FBI and numbers)


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed:\n{r.stderr[-1500:]}")


def _font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    try:
        return ImageFont.truetype(ARABIC_FONT, size)
    except OSError:
        return ImageFont.load_default()


# ---------- pictures ----------

def compose_frame(src: Path, kind: str, out: Path) -> None:
    """One 1080x1920 still per scene. Photos are cropped to fill; documents sit whole on a dark, blurred desk."""
    im = Image.open(src).convert("RGB")
    if kind == "photo":
        r = max(W / im.width, H / im.height)
        im = im.resize((round(im.width * r), round(im.height * r)), Image.LANCZOS)
        im = im.crop(((im.width - W) // 2, (im.height - H) // 2, (im.width - W) // 2 + W, (im.height - H) // 2 + H))
        im.save(out)
        return
    bg = im.copy()
    r = max(W / bg.width, H / bg.height)
    bg = bg.resize((round(bg.width * r), round(bg.height * r)), Image.LANCZOS).filter(ImageFilter.GaussianBlur(40))
    bg = bg.crop(((bg.width - W) // 2, (bg.height - H) // 2, (bg.width - W) // 2 + W, (bg.height - H) // 2 + H))
    bg = Image.eval(bg, lambda v: int(v * 0.22))
    r = min(860 / im.width, 1180 / im.height)
    fg = im.resize((round(im.width * r), round(im.height * r)), Image.LANCZOS)
    pad = 14
    card = Image.new("RGB", (fg.width + 2 * pad, fg.height + 2 * pad), (226, 220, 205))
    card.paste(fg, (pad, pad))
    shadow = Image.new("RGBA", (card.width + 80, card.height + 80), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rectangle((40, 50, 40 + card.width, 50 + card.height), fill=(0, 0, 0, 200))
    shadow = shadow.filter(ImageFilter.GaussianBlur(24))
    x, y = (W - card.width) // 2, (H - card.height) // 2 - 90
    bg = bg.convert("RGBA")
    bg.alpha_composite(shadow, (x - 40, y - 40))
    bg.paste(card, (x, y))
    bg.convert("RGB").save(out)


def scene_clip(frame: Path, length: float, idx: int, out: Path) -> None:
    n = max(1, round(length * FPS))
    zoom_in = idx % 2 == 0
    z = f"1+0.10*on/{n}" if zoom_in else f"1.10-0.10*on/{n}"
    vf = (f"scale={W * 2}:{H * 2},zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={n}:s={W}x{H}:fps={FPS},"
          f"noise=alls=9:allf=t,vignette=PI/5,format=yuv420p")
    run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-i", str(frame), "-vf", vf, "-t", f"{length:.3f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "fast", "-crf", "17", str(out)])


# ---------- subtitles (Darija, drawn with PIL) ----------

def _wrap(draw, text: str, font, max_w: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font, direction="rtl", language="ar") <= max_w or not cur:
            cur = t
        else:
            lines.append(cur); cur = w
    return lines + ([cur] if cur else [])


def subtitle_png(text: str, out: Path, size: int = 66) -> None:
    font = _font(size)
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    lines = _wrap(probe, text, font, W - 150)
    lh = int(size * 1.55)
    im = Image.new("RGBA", (W, lh * len(lines) + 40), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    for i, ln in enumerate(lines):
        d.text((W // 2, 20 + lh * i + lh // 2), ln, font=font, fill=BONE + (255,), anchor="mm", direction="rtl", language="ar",
               stroke_width=7, stroke_fill=(0, 0, 0, 255))
    im.save(out)


def title_png(case: dict, out: Path) -> None:
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rectangle((0, 560, W, 1360), fill=(0, 0, 0, 150))
    d.text((W // 2, 700), case["series_ar"], font=_font(78), fill=GOLD + (255,), anchor="mm", direction="rtl", language="ar", stroke_width=6, stroke_fill=(0, 0, 0, 255))
    size = 190
    while size > 80 and d.textlength(case["title_en"].upper(), font=ImageFont.truetype("/System/Library/Fonts/Supplemental/Impact.ttf", size)) > W - 120:
        size -= 6                                                    # a long title shrinks to fit the width
    d.text((W // 2, 880), case["title_en"].upper(), font=ImageFont.truetype("/System/Library/Fonts/Supplemental/Impact.ttf", size), fill=BONE + (255,),
           anchor="mm", stroke_width=6, stroke_fill=(0, 0, 0, 255))
    d.text((W // 2, 1100), case["title_ar"], font=_font(92), fill=BONE + (255,), anchor="mm", direction="rtl", language="ar", stroke_width=7, stroke_fill=(0, 0, 0, 255))
    im.save(out)


import re
_MARKS = re.compile("[\u064B-\u065F\u0670]")                      # Arabic diacritics: the voice service rejects some, and subtitles read cleaner without them


def strip_marks(t: str) -> str:
    return _MARKS.sub("", t)


def split_phrases(ar: str, words_per: int = 4) -> list[str]:
    w = ar.split()
    chunks = [" ".join(w[i:i + words_per]) for i in range(0, len(w), words_per)]
    if len(chunks) > 1 and len(chunks[-1].split()) <= 1:
        chunks[-2] += " " + chunks.pop()
    return chunks


# ---------- voice ----------

async def _speak(text: str, voice: str, rate: str, out: Path) -> None:
    await edge_tts.Communicate(text, voice, rate=rate).save(str(out))


def synth_voice(case: dict, work: Path) -> list[float]:
    """Per-scene narration mp3 files; returns each one's length."""
    lens = []
    for i, sc in enumerate(case["scenes"], 1):
        mp3 = work / f"v{i:02d}.mp3"
        if not mp3.exists():
            asyncio.run(_speak(strip_marks(sc.get("voice_text") or sc["en"]), case.get("voice", "en-US-GuyNeural"), case.get("rate", "-6%"), mp3))
        lens.append(sv.probe_duration(mp3))
    return lens


def build(ep: Path) -> Path:
    case = json.loads((ep / "case.json").read_text(encoding="utf-8"))
    work = ep / "build"
    work.mkdir(exist_ok=True)
    scenes = case["scenes"]
    rec = ep / case.get("narration", "narration.mp3")         # your own recording: every line is timed from it (narration_file.align)
    GAP, LEAD, TAIL = 0.45, 1.6, 1.8                      # pause between lines; the title card before the first line; the hold at the very end
    word_times = None
    if rec.exists():
        if case.get("lines"):                             # Darija recording: the speech span [start, end] of every line, found from the pauses (no transcription)
            st = [a for a, b in case["lines"]]
            speech_end = case["lines"][-1][1]
            words = None
        else:
            import narration_file as nf
            words, st, speech_end = nf.align(rec, [strip_marks(sc["ar"]) for sc in scenes])
        t0 = max(0.0, st[0] - 0.05)
        starts = [LEAD + x - t0 for x in st]
        lens = [(case["lines"][i][1] - st[i]) if words is None else (words[i][-1][1] - st[i]) for i in range(len(scenes))]
        word_times = None if words is None else [[(LEAD + a - t0, LEAD + b - t0, tok) for a, b, tok in ln] for ln in words]
        total = LEAD + (speech_end - t0) + TAIL
        run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t0:.3f}", "-i", str(rec), "-af", f"adelay={int(LEAD * 1000)}|{int(LEAD * 1000)},apad=whole_dur={total:.2f}",
             "-t", f"{total:.2f}", "-ar", "44100", "-ac", "1", str(work / "voice.wav")])
    else:
        lens = synth_voice(case, work)
        starts, t = [], LEAD
        for L in lens:
            starts.append(t); t += L + GAP
        total = t - GAP + TAIL

    # clips: each scene's picture covers its line plus the gap (the first also covers the title lead-in, the last the tail)
    clips = []
    for i, sc in enumerate(scenes):
        begin = 0.0 if i == 0 else starts[i]
        end = (starts[i + 1] if i + 1 < len(scenes) else total)
        frame = work / f"frame{i:02d}.png"
        compose_frame(ep / sc["image"], sc.get("kind", "photo"), frame)
        clip = work / f"clip{i:02d}.mp4"
        scene_clip(frame, end - begin, i, clip)
        clips.append(clip)
    lst = work / "clips.txt"
    lst.write_text("".join(f"file '{c.name}'\n" for c in clips), encoding="utf-8")
    base = work / "base.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(base)])

    # subtitles: a PNG per Darija phrase, shown for its share of the line (a transparent video built from a concat list)
    events = []                                              # (start, end, png or None)
    cur = 0.0
    tp = work / "title.png"; title_png(case, tp)
    events.append((0.15, LEAD + 0.5, tp, "title"))
    for i, sc in enumerate(scenes):
        phrases = split_phrases(strip_marks(sc["ar"]))
        chars = sum(len(p) for p in phrases) or 1
        s = starts[i]
        wi = 0
        for k, p in enumerate(phrases):
            png = work / f"sub{i:02d}_{k}.png"
            subtitle_png(p, png)
            if word_times:                                   # recorded voice: a phrase lives from its first word to its last
                n = len(p.split())
                chunk = word_times[i][wi:wi + n]; wi += n
                a = chunk[0][0]
                b = (word_times[i][wi][0] if wi < len(word_times[i]) else chunk[-1][1] + 0.25)
                events.append((a, max(b, a + 0.3), png, "sub"))
                continue
            share = lens[i] * len(p) / chars
            events.append((s, s + share, png, "sub"))
            s += share
    # one overlay stream per kind, so a title and a phrase can't collide
    for kind, anchor_y in (("title", 0), ("sub", None)):
        evs = [e for e in events if e[3] == kind]
        seq, tcur = [], 0.0
        blank = work / "blank.png"
        Image.new("RGBA", (W, H if kind == "title" else 1), (0, 0, 0, 0)).save(blank)
        for (a, b, png, _) in evs:
            if a > tcur:
                seq.append((blank, a - tcur))
            seq.append((png, b - a)); tcur = b
        if tcur < total:
            seq.append((blank, total - tcur))
        if kind == "sub":                                    # phrases are different heights: pad every one to the same canvas, anchored low
            for (png, _) in seq:
                im = Image.open(png)
                canvas = Image.new("RGBA", (W, 420), (0, 0, 0, 0))
                canvas.alpha_composite(im, (0, 420 - im.height - 0 if im.height <= 420 else 0))
                canvas.save(png)
        cl = work / f"{kind}_list.txt"
        cl.write_text("".join(f"file '{p.name}'\nduration {d:.3f}\n" for p, d in seq) + f"file '{seq[-1][0].name}'\n", encoding="utf-8")
        run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(cl), "-vf", f"fps={FPS},format=rgba", "-c:v", "qtrle", str(work / f"{kind}.mov")])

    # audio: the voice lines placed on the timeline (or your recording), a tense bed under them
    voice = work / "voice.wav"
    if not rec.exists():
        inputs, parts = [], []
        for i in range(len(scenes)):
            inputs += ["-i", str(work / f"v{i + 1:02d}.mp3")]
            parts.append(f"[{i}:a]adelay={int(starts[i] * 1000)}|{int(starts[i] * 1000)}[a{i}]")
        mix = "".join(f"[a{i}]" for i in range(len(scenes)))
        run(["ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(parts) + f";{mix}amix=inputs={len(scenes)}:normalize=0:duration=longest,apad=whole_dur={total:.2f}[v]",
             "-map", "[v]", "-t", f"{total:.2f}", str(voice)])
    music = work / "music.wav"
    sv.synthesize_tense_music(total, music)
    audio = work / "audio.m4a"
    sv.mix_audio(voice, music, audio)

    out = ep / f"{ep.name}-CASE.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-i", str(base), "-i", str(work / "title.mov"), "-i", str(work / "sub.mov"), "-i", str(audio),
         "-filter_complex", f"[0:v][1:v]overlay=0:0:eof_action=pass[t];[t][2:v]overlay=0:{H - 420 - 330}:eof_action=pass[v]",
         "-map", "[v]", "-map", "3:a", "-t", f"{total:.2f}", "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-profile:v", "high", "-pix_fmt", "yuv420p",
         "-maxrate", "16M", "-bufsize", "32M", "-movflags", "+faststart", "-c:a", "aac", "-b:a", "192k", str(out)])
    (ep / "credit.txt").write_text(case.get("credit", ""), encoding="utf-8")
    print(f"[case] {out}  ({total:.1f}s)")
    return out


if __name__ == "__main__":
    build(Path(sys.argv[1]).resolve())
