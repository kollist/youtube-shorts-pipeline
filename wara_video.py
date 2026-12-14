"""
wara_video.py - builds a وراء الباب episode video from a finished episode folder.

    python wara_video.py stories/wara-al-bab/episodes/ep01

Needs in the folder: story.json (scenes, each with an image and its narration text, plus an "edit" block), narration.mp3 and
alignment.json from ElevenLabs (character timestamps), and images/sceneNN.png.

What it does:
  - cuts the recorded narration at chosen phrases and inserts silences (no re-recording, no credits);
  - one picture per scene with a slow, smooth camera move (sub-pixel, no jitter), crossfades, film grain and a vignette;
  - Arabic captions a few words at a time, the spoken word in amber, tashkeel removed for reading;
  - a sound bed (drone, room tone) that drops to real silence where the story says so, plus timed effects
    (key in a lock, footsteps behind a door, phone line, three knocks, morning birds);
  - a small brand mark at the top and a short end card.
Output: <episode>/wara-epNN.mp4 (1080x1920, 30 fps).
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).parent
SFX = ROOT / "assets" / "sfx"
W, H, FPS, SR = 1080, 1920, 30, 44100
PLASTER, AMBER, SOOT = (221, 211, 190), (232, 172, 92), (17, 21, 19)
CAPTION_FONT = ("/System/Library/Fonts/GeezaPro.ttc", 1)
TITLE_FONT = ("/System/Library/Fonts/Supplemental/KufiStandardGK.ttc", 0)
KNOCK_HITS = [(0.06, 0.25), (0.24, 0.44), (0.43, 0.6)]   # the three single hits inside the knock recording
TASHKEEL = re.compile(r"[ً-ْٰ]")

SOUNDS = {   # name: (file, start second inside the file, length)
    "key": (SFX / "lib" / "old_door_lock_key_9af9f6_0.mp3", 17.55, 2.4),
    "steps": (SFX / "lib" / "shuffling_footsteps_slippers_cb3304_0.mp3", 3.8, 6.5),   # slow slippers (user's pick)
    "music_box": (SFX / "lib" / "old_music_box_melody_3734ed_0.mp3", 0.0, None),
    "phone": (SFX / "lib" / "telephone_line_static_b75568_0.mp3", 0.0, 6.0),
    "knock": (SFX / "lib" / "knocking_on_wooden_door_4f7ef9_0.mp3", 0.06, 0.6),   # wooden door, recorded from inside
    "birds": (SFX / "kh_birds_morning_2.mp3", 11.0, 30.0),
    "drone": (SFX / "pixabay_drone1.mp3", 0.0, None),
    "room": (SFX / "lib" / "empty_room_tone_59eb76_0.mp3", 0.0, None),
    "swell": (SFX / "pixabay_swell1.mp3", 0.0, None),
    "ding": (SFX / "lib" / "elevator_ding_62a796_0.mp3", 1.1, 1.8),               # old elevator chime
    "lift_door": (SFX / "lib" / "elevator_door_open_close_372759_0.mp3", 0.4, 5.0),  # steel elevator door sliding
    "stairs": (SFX / "lib" / "footsteps_stairs_echo_e4b098_0.mp3", 0.0, 11.5),     # slow steps up a stone stairwell, echo
    "hum": (SFX / "lib" / "fluorescent_light_hum_5460af_0.mp3", 0.0, None),        # fluorescent tube hum
    "rain": (SFX / "lib" / "rain_window_2642b4_0.mp3", 0.0, None),                 # rain against glass (CC0)
    "static": (SFX / "lib" / "tv_static_95607f_0.mp3", 0.0, None),                  # old monitor / TV static (CC0)
    "drip": (SFX / "lib" / "slow_dripping_water_8271cc_0.mp3", 0.0, None),          # slow drips
    "wet_steps": (SFX / "lib" / "wet_footsteps_30091d_0.mp3", 0.0, None),           # wet footsteps
    "buzz": (SFX / "lib" / "electrical_buzz_transformer_1c5a56_0.mp3", 0.0, None),  # electrical buzz
    "creak": (SFX / "lib" / "creaking_floor_footsteps_80f247_0.mp3", 0.0, None),    # slow creaking floor steps
    "clock": (SFX / "lib" / "clock_ticking_slowly_eb8b6d_0.mp3", 0.0, None),        # a slow clock in a quiet room
}


# ---------- audio helpers ----------
def load(path, start=0.0, dur=None, af=None) -> np.ndarray:
    cmd = ["ffmpeg", "-v", "error", "-ss", str(start), "-i", str(path)]
    if dur:
        cmd += ["-t", str(dur)]
    if af:
        cmd += ["-af", af]
    cmd += ["-ac", "1", "-ar", str(SR), "-f", "f32le", "-"]
    return np.frombuffer(subprocess.run(cmd, capture_output=True, check=True).stdout, np.float32).copy()


def fade(x, a=0.05, b=0.2):
    x = x.copy()
    na, nb = min(int(a * SR), len(x)), min(int(b * SR), len(x))
    if na: x[:na] *= np.linspace(0, 1, na)
    if nb: x[-nb:] *= np.linspace(1, 0, nb)
    return x


def lowpass(x, k=9):
    return np.convolve(x, np.ones(k) / k, "same").astype(np.float32)


def looped(name, seconds):
    f, s, _ = SOUNDS[name]
    base = load(f, s)
    reps = int(np.ceil(seconds * SR / max(len(base), 1))) + 1
    return np.tile(base, reps)[: int(seconds * SR)]


def db(v):
    return 10 ** (v / 20)


def add(track, clip, t, gain_db=0.0):
    i = int(max(t, 0) * SR)
    if i >= len(track):
        return
    n = min(len(clip), len(track) - i)
    track[i:i + n] += clip[:n] * db(gain_db)


# ---------- timeline ----------
class Timeline:
    """Maps the recorded narration to the edited video: cut points after chosen phrases, each followed by inserted silence."""

    def __init__(self, ep: Path, story: dict):
        al = json.loads((ep / "alignment.json").read_text())["alignment"]
        self.chars, self.st, self.en = al["characters"], al["character_start_times_seconds"], al["character_end_times_seconds"]
        self.text = "".join(self.chars)
        e = story.get("edit", {})
        self.preroll = float(e.get("preroll", 1.0))
        self.cuts = []                                   # (original cut time, silence seconds), sorted
        for p in e.get("pauses", []):
            i = self.find_end(p["after"])
            nxt = self.st[i + 1] if i + 1 < len(self.st) else self.en[i]
            self.cuts.append(((self.en[i] + nxt) / 2, float(p["sec"]), i))     # (cut time, silence, last char index before it)
        self.cuts.sort()
        self.voice_end = self.en[-1]

    def find(self, phrase, start=0):
        j = self.text.find(phrase, start)
        if j < 0:
            raise ValueError(f"Phrase not found in the narration: {phrase}")
        return j

    def find_word(self, word, start=0):
        """Like find, but only where a whole word starts (so "في" never matches inside "وفي")."""
        j = self.find(word, start)
        while j > 0 and self.text[j - 1] not in " \n":
            j = self.find(word, j + 1)
        return j

    def find_end(self, phrase):
        return self.find(phrase) + len(phrase) - 1

    def shift(self, t, idx=None):
        """Original time -> edited time. With idx (a character index) the inserted silences are counted by position in the
        text, which is exact even when ElevenLabs' character times overlap at punctuation."""
        if idx is not None:
            return t + self.preroll + sum(s for c, s, ci in self.cuts if ci < idx)
        return t + self.preroll + sum(s for c, s, ci in self.cuts if c <= t)

    def phrase_start(self, phrase):
        j = self.find(phrase)
        return self.shift(self.st[j], j)

    def phrase_end(self, phrase):
        i = self.find_end(phrase)
        return self.shift(self.en[i], i)

    def narration(self, path) -> np.ndarray:
        a = load(path)
        edges = [0.0] + [c for c, _, _ in self.cuts] + [len(a) / SR]
        out = [np.zeros(int(self.preroll * SR), np.float32)]
        for k in range(len(edges) - 1):
            seg = a[int(edges[k] * SR): int(edges[k + 1] * SR)]
            out.append(fade(seg, 0.01, 0.03))
            if k < len(self.cuts):
                out.append(np.zeros(int(self.cuts[k][1] * SR), np.float32))
        return np.concatenate(out)

    def words(self):
        """Every spoken word with its edited start/end time."""
        out = []
        for m in re.finditer(r"\S+", self.text):
            a, b = m.start(), m.end() - 1
            out.append({"text": m.group(), "i": a, "t0": self.shift(self.st[a], a), "t1": self.shift(self.en[b], b)})
        return out


# ---------- pictures ----------
def ease(p):
    return p * p * (3 - 2 * p)


def frame_of(img: Image.Image, move: dict, p: float) -> Image.Image:
    """One frame of a slow camera move. move = {z0, z1, cx, cy} (zoom from/to, focus point 0..1); sub-pixel crop."""
    q = ease(p)
    z = move.get("z0", 1.0) + (move.get("z1", 1.08) - move.get("z0", 1.0)) * q
    fx = 0.5 + (move.get("cx", 0.5) - 0.5) * q
    fy = 0.5 + (move.get("cy", 0.5) - 0.5) * q
    fx += move.get("pan", 0.0) * (q - 0.5)
    iw, ih = img.size
    cw, ch = iw / z, ih / z
    x0 = min(max(fx * iw - cw / 2, 0), iw - cw)
    y0 = min(max(fy * ih - ch / 2, 0), ih - ch)
    return img.resize((W, H), Image.BICUBIC, box=(x0, y0, x0 + cw, y0 + ch))


def vignette():
    y, x = np.mgrid[0:H, 0:W].astype(np.float32)
    r = np.sqrt(((x - W / 2) / (W * 0.62)) ** 2 + ((y - H / 2) / (H * 0.62)) ** 2)
    return np.clip(1.05 - 0.55 * r ** 2.2, 0.35, 1.0)[..., None]


# ---------- text ----------
def _font(spec, size):
    return ImageFont.truetype(spec[0], size, index=spec[1])


def caption_layer(words, active, size=76, max_w=940):
    """Right-to-left row of words, the active one in amber, outlined. Returns an RGBA image (W x 260)."""
    f = _font(CAPTION_FONT, size)
    space = int(size * 0.32)
    sizes = [f.getbbox(w, direction="rtl", language="ar") for w in words]
    widths = [b[2] - b[0] for b in sizes]
    total = sum(widths) + space * (len(words) - 1)
    if total > max_w and size > 52:
        return caption_layer(words, active, size - 6, max_w)
    layer = Image.new("RGBA", (W, 260), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    x = (W + total) // 2                                   # start at the right edge
    for k, w in enumerate(words):
        x -= widths[k]
        col = AMBER if k == active else PLASTER
        d.text((x - sizes[k][0], 120 - size // 2 - sizes[k][1] // 2), w, font=f, fill=col + (255,), direction="rtl",
               language="ar", stroke_width=5, stroke_fill=(8, 8, 8, 235))
        x -= space
    shadow = layer.split()[3].filter(ImageFilter.GaussianBlur(10)).point(lambda v: v * 0.55)
    out = Image.new("RGBA", (W, 260), (0, 0, 0, 0))
    out.paste((0, 0, 0, 255), (0, 8), shadow)
    return Image.alpha_composite(out, layer)


def question_layer(words, active, size=80, max_w=900):
    """The closing question as a centred card: the words wrapped over a few lines, the spoken one in amber."""
    f = _font(CAPTION_FONT, size)
    space = int(size * 0.32)
    widths = [(lambda b: b[2] - b[0])(f.getbbox(w, direction="rtl", language="ar")) for w in words]
    lines, cur, cw = [], [], 0
    for k, w in enumerate(widths):
        if cur and (cw + space + w > max_w or re.search(r"(\.\.\.|…|،)$", words[cur[-1]])):   # wrap, and always break after "..." or a comma
            lines.append(cur)
            cur, cw = [], 0
        cw += (space if cur else 0) + w
        cur.append(k)
    lines.append(cur)
    if len(lines) >= 2 and len(lines[-1]) == 1 and len(lines[-2]) > 2:    # no lonely last word
        lines[-2:] = [lines[-2][:-1], [lines[-2][-1]] + lines[-1]]
    out = Image.new("RGBA", (W, 160 * len(lines) + 120), (0, 0, 0, 0))
    for r, ln in enumerate(lines):
        row = caption_layer([words[k] for k in ln], ln.index(active) if active in ln else -1, size=size, max_w=max_w + 60)
        out.alpha_composite(row, (0, 160 * r))
    return out


def text_image(txt, size, color, spec=TITLE_FONT, alpha=255):
    f = _font(spec, size)
    b = f.getbbox(txt, direction="rtl", language="ar")
    im = Image.new("RGBA", (b[2] - b[0] + 40, b[3] - b[1] + 40), (0, 0, 0, 0))
    ImageDraw.Draw(im).text((20 - b[0], 20 - b[1]), txt, font=f, fill=color + (alpha,), direction="rtl", language="ar")
    return im


def caption_chunks(words, scene_starts, max_words=3):
    """Groups words into short caption chunks: break on punctuation, long pauses, scene changes or every few words."""
    chunks, cur = [], []
    for k, w in enumerate(words):
        cur.append(w)
        nxt = words[k + 1] if k + 1 < len(words) else None
        brk = (len(cur) >= max_words or re.search(r"[.،:!؟…]$", w["text"]) or nxt is None
               or nxt["t0"] - w["t1"] > 0.45 or any(w["t1"] < s <= nxt["t0"] for s in scene_starts))
        if brk:
            chunks.append(cur)
            cur = []
    return chunks


# ---------- build ----------
def build_wara_video(ep_dir: str, cancel_event=None) -> Path:
    ep = Path(ep_dir)
    story = json.loads((ep / "story.json").read_text())
    edit = story.get("edit", {})
    tl = Timeline(ep, story)
    voice = tl.narration(ep / "narration.mp3")
    words = tl.words()

    # scene timing: each scene starts just before its first word is spoken
    starts = []
    for k, sc in enumerate(story["scenes"]):
        first = sc["lines"][0]["text"].split()[0]
        pos = tl.find_word(first, words[0]["i"] if k == 0 else starts[-1][1] + 1)
        starts.append((max(0.0, tl.shift(tl.st[pos], pos) - 0.25) if k else 0.0, pos))
    talk_end = tl.shift(tl.voice_end, len(tl.text))
    q_phrase = edit.get("question_from")                 # the closing question the narrator asks (shown big on screen)
    q_t0 = tl.phrase_start(q_phrase) - 0.35 if q_phrase else None
    end_card = float(edit.get("end_card", 2.8))
    dur = talk_end + float(edit.get("end_hold", 0.8)) + end_card
    scene_t = [s for s, _ in starts] + [dur]

    # ---- audio ----
    n = int(dur * SR) + SR
    mix = np.zeros(n, np.float32)
    add(mix, voice, 0.0)
    # background: the dark score (user's pick), following a tension value per scene
    import wara_beds
    tens = edit.get("tension") or [0.4] * len(story["scenes"])
    secs = int(np.ceil(n / SR)) + 1
    curve = [tens[max(i for i in range(len(tens)) if scene_t[i] <= sec)] if sec < dur else 0.0 for sec in range(secs)]
    bed = wara_beds.score(n, curve, high=bool(edit.get("bed_high", True))) * db(float(edit.get("bed_gain", -14)))
    bed += looped("room", n / SR) * db(-34)
    env = np.ones(n, np.float32)
    quiet = np.zeros(n, np.float32)                       # marks the story's silences (a faint room tone stays: real, not digital)
    for s in edit.get("silence", []):                    # the story's own silences: the bed really drops out
        t0 = tl.phrase_end(s["after"]) + s.get("offset", 0.0)
        t1 = tl.phrase_start(s["until"]) + s.get("until_offset", 0.0) if "until" in s else t0 + s["sec"]
        a, b = int(t0 * SR), int(t1 * SR)
        env[a:b] = 0.0
        quiet[a:b] = 1.0
        r = int(0.35 * SR)
        env[max(a - r, 0):a] = np.minimum(env[max(a - r, 0):a], np.linspace(1, 0, a - max(a - r, 0)))
        env[b:b + r] = np.minimum(env[b:b + r], np.linspace(0, 1, len(env[b:b + r])))
    ms = int(edit.get("morning_scene", len(story["scenes"])))     # the morning scene (1-based; default the last; 0 = none): night bed fades out
    ms = ms or len(story["scenes"]) + 1
    morning = scene_t[ms - 1]
    m0 = int(morning * SR)
    r = min(int(1.2 * SR), n - m0)
    env[m0:m0 + r] *= np.linspace(1, 0, r)
    env[m0 + r:] = 0.0
    if edit.get("night_again") and ms < len(story["scenes"]):     # a closing sting after the morning: the dark comes back...
        a0 = int(scene_t[ms] * SR)
        ra = min(int(0.8 * SR), n - a0)
        env[a0:a0 + ra] = np.linspace(0, 1, ra)
        env[a0 + ra:] = 1.0
        cut = int(((q_t0 if q_t0 else talk_end) + 0.25) * SR)    # ...and cuts out dead when the last story word lands (before the question)
        env[cut:] = 0.0
    if q_t0 is not None:                                          # the closing question is asked in near-silence
        cq = int((q_t0 + 0.25) * SR)
        rq = min(int(0.3 * SR), max(n - cq, 0))
        env[cq:cq + rq] = np.minimum(env[cq:cq + rq], np.linspace(1, 0, rq))
        env[cq + rq:] = 0.0
        quiet[cq:] = 1.0
    mix += bed * env + looped("room", n / SR) * db(-44) * quiet
    for cue in edit.get("sfx", []):
        name = cue["sound"]
        f, s, d = SOUNDS[name]
        s, d = float(cue.get("from", s)), cue.get("len", d)          # a cue can pick its own part of the recording
        if name == "knock":                               # real knocks: a different single hit each time (natural variation)
            hits = [fade(load(f, h0, h1 - h0), 0.002, 0.03) for h0, h1 in KNOCK_HITS]
        clip = load(f, s, d)
        if cue.get("muffled"):                            # behind a closed door, in an empty room
            clip = load(f, s, d, af="lowpass=f=1100,highpass=f=80,aecho=0.8:0.5:45|90:0.25|0.12")
            clip = clip / (np.abs(clip).max() + 1e-9) * 0.5
        if cue.get("dur"):
            clip = clip[: int(float(cue["dur"]) * SR)]
        if name != "knock":
            clip = fade(clip, cue.get("fade_in", 0.05), cue.get("fade_out", 0.4))
        if "at" in cue:
            t = float(cue["at"])
        elif "after" in cue:
            t = tl.phrase_end(cue["after"]) + cue.get("offset", 0.0)
        else:
            t = tl.phrase_start(cue["on"]) + cue.get("offset", 0.0)
        for r in range(int(cue.get("repeat", 1))):
            add(mix, hits[r % len(hits)] if name == "knock" else clip, t + r * float(cue.get("every", 0.9)), cue.get("gain", -12))
    mix = mix[: int(dur * SR)]
    mix /= max(1.0, np.abs(mix).max() / 0.95)
    wav = ep / "build_wara_audio.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "f32le", "-ar", str(SR), "-ac", "1", "-i", "-",
                    "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-ar", str(SR), "-ac", "2", str(wav)],
                   input=mix.astype(np.float32).tobytes(), check=True)

    # ---- pictures + text ----
    imgs = [Image.open(ep / sc["image"]).convert("RGB") for sc in story["scenes"]]
    moves = edit.get("moves", [{}] * len(imgs))
    xf_default = float(edit.get("crossfade", 0.3))
    hard = set(edit.get("hard_cuts", []))               # scene numbers that cut in hard
    chunks = caption_chunks(words, scene_t[1:-1])
    for c in chunks:
        c_text = [TASHKEEL.sub("", w["text"]) for w in c]
        for w, t in zip(c, c_text):
            w["shown"] = t.replace(":", "")               # the caption font has no colon glyph (it drew a box)
    cap_cache = {}
    q_cache = {}
    q_words = [w for c in chunks for w in c if q_t0 is not None and w["t0"] >= q_t0]
    vig = vignette()
    rng = np.random.default_rng(7)
    grain = [rng.normal(0, 9, (H // 2, W // 2, 1)).astype(np.float32) for _ in range(6)]
    grain = [np.asarray(Image.fromarray(np.clip(g[..., 0] + 128, 0, 255).astype(np.uint8)).resize((W, H), Image.BILINEAR)).astype(np.float32)[..., None] - 128 for g in grain]
    brand = text_image(story.get("title_lines", ["وراء الباب"])[0], 44, PLASTER, alpha=150)
    end_title = text_image(story.get("title_lines", ["وراء الباب"])[0], 120, PLASTER)
    end_tag = text_image("كل باب يخفي حكاية.", 54, AMBER, spec=CAPTION_FONT)
    fade_in = float(edit.get("fade_in", 0.5))
    hook_sec = float(edit.get("hook_sec", 0.0))
    outro_sec = float(edit.get("outro_sec", 0.0))
    outro = caption_layer(TASHKEEL.sub("", edit["outro_text"]).split(), 1, size=58) if edit.get("outro_text") and outro_sec else None
    hook = caption_layer(TASHKEEL.sub("", edit["hook_text"]).split(), int(edit.get("hook_amber", 1)), size=84) if edit.get("hook_text") and hook_sec else None

    out = ep / f"wara-ep{int(story.get('episode', 1)):02d}.mp4"
    enc = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
                            "-i", str(wav), "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "medium", "-crf", "23", "-maxrate", "7M", "-bufsize", "14M",
                            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-shortest", "-movflags", "+faststart", str(out)],
                           stdin=subprocess.PIPE)
    total = int(dur * FPS)
    end_start = dur - end_card
    for fi in range(total):
        if cancel_event is not None and cancel_event.is_set():
            enc.kill()
            raise RuntimeError("Cancelled")
        t = fi / FPS
        k = max(i for i in range(len(imgs)) if scene_t[i] <= t)
        p = (t - scene_t[k]) / max(scene_t[k + 1] - scene_t[k], 1e-3)
        fr = np.asarray(frame_of(imgs[k], moves[k], p)).astype(np.float32)
        xf = 0.0 if (k + 2) in hard else float(moves[k + 1].get("xfade", xf_default)) if k + 1 < len(imgs) else 0.0
        if k + 1 < len(imgs) and xf and t > scene_t[k + 1] - xf:     # crossfade into the next scene
            a = (t - (scene_t[k + 1] - xf)) / xf
            nxt = np.asarray(frame_of(imgs[k + 1], moves[k + 1], 0.0)).astype(np.float32)
            fr = fr * (1 - a) + nxt * a
        if t < fade_in:
            fr *= t / fade_in
        if q_t0 is not None and q_t0 <= t <= end_start:    # the question: the picture sinks into the dark behind it
            fr *= max(0.25, 1 - (t - q_t0) / 0.6 * 0.75)
        if t > end_start:                                  # end card: picture sinks into the dark
            fr *= max(0.22, 1 - (t - end_start) / 0.8 * 0.78)
        fr = fr * vig + grain[fi % len(grain)]
        img = Image.fromarray(np.clip(fr, 0, 255).astype(np.uint8)).convert("RGBA")
        if t < end_start:
            img.alpha_composite(brand, (W - brand.width - 50, 70))
            if hook is not None and t < hook_sec:          # the hook line on screen, for people watching muted
                ha = min(1.0, (hook_sec - t) / 0.4)
                h2 = hook if ha >= 1 else hook.copy()
                if ha < 1:
                    h2.putalpha(h2.split()[3].point(lambda v: int(v * ha)))
                img.alpha_composite(h2, (0, int(edit.get("hook_y", 330))))   # hook_y: move it off a face
            if outro is not None and t > dur - outro_sec:   # the closing follow line
                oa = min(1.0, (t - (dur - outro_sec)) / 0.5)
                o2 = outro.copy()
                o2.putalpha(o2.split()[3].point(lambda v: int(v * oa)))
                img.alpha_composite(o2, (0, 1300 if q_t0 is not None else 820))   # under the question card, if there is one
            cur = next((c for c in chunks if c[0]["t0"] - 0.08 <= t <= c[-1]["t1"] + 0.35), None)
            if q_t0 is not None and t >= q_t0:            # question on screen instead of the normal captions
                cur = None
                qa = min(1.0, (t - q_t0) / 0.4)
                act = max([i for i, w in enumerate(q_words) if w["t0"] - 0.05 <= t] or [-1])
                if act not in q_cache:
                    q_cache[act] = question_layer([w["shown"] for w in q_words], act)
                q2 = q_cache[act] if qa >= 1 else q_cache[act].copy()
                if qa < 1:
                    q2.putalpha(q2.split()[3].point(lambda v: int(v * qa)))
                img.alpha_composite(q2, (0, 720))
            if cur:
                act = max([i for i, w in enumerate(cur) if w["t0"] - 0.05 <= t] or [0])
                key = (id(cur), act)
                if key not in cap_cache:
                    cap_cache = {key: caption_layer([w["shown"] for w in cur], act)}
                img.alpha_composite(cap_cache[key], (0, 1330))
        else:
            a = min(1.0, (t - end_start - 0.3) / 0.6)
            if a > 0:
                for layer, y in ((end_title, 800), (end_tag, 990)):
                    l2 = layer.copy()
                    l2.putalpha(l2.split()[3].point(lambda v: int(v * a)))
                    img.alpha_composite(l2, ((W - layer.width) // 2, y))
        enc.stdin.write(img.convert("RGB").tobytes())
    enc.stdin.close()
    enc.wait()
    wav.unlink(missing_ok=True)
    print(f"[wara] {out.name}: {dur:.1f} s")
    return out


if __name__ == "__main__":
    build_wara_video(sys.argv[1])
