"""
medina_sfx.py
The sound of the "Khobbir" (الخُبِّيرْ = "the tales") series: night in a Moroccan medina, built from instruments you hear in gnawa and in the street - all synthesised
here (no samples, no licences):

  guembri   the three-string gnawa bass lute: a low plucked note with a skin thump and the buzz of its metal rattle; a sparse slow ostinato
  bendir    the frame drum with a snare string: a low "doum", a high "tak", a buzzing roll - used as the heartbeat and the scare
  qraqeb    the iron castanets: bright metallic clatter in the gnawa 6/8 groove; it only enters when the dread does
  ney       the breathy end-blown flute, in a Hijaz-like mode (the minor second then the augmented second), for the lonely phrases
  night     wind through a riad courtyard, far crickets, a dripping well with a long echo

Everything returns a mono float array at music.SR. horror_video.py places them when a story says "design": "medina".
"""

import numpy as np

from music import SR

_rng = np.random.default_rng(11)


def _t(sec: float) -> np.ndarray:
    return np.arange(int(sec * SR)) / SR


def _lp(x: np.ndarray, k: int) -> np.ndarray:
    return np.convolve(x, np.ones(k) / k, mode="same") if k > 1 else x


def _echo(x: np.ndarray, taps=((0.13, 0.42), (0.29, 0.3), (0.51, 0.2), (0.83, 0.12))) -> np.ndarray:
    out = x.copy()
    for d, g in taps:
        n = int(d * SR)
        if n < len(x):
            out[n:] += x[:-n] * g
    return out


# ---------------------------------------------------------------- instruments
def guembri(freq: float = 55.0, dur: float = 1.8, hard: float = 1.0) -> np.ndarray:
    """A plucked low string (Karplus-Strong) with the dull skin thump of the body and the faint buzz of the iron rattles."""
    n = int(dur * SR); p = max(2, int(SR / freq))
    buf = _rng.uniform(-1, 1, p) * 0.9
    buf = _lp(buf, 4)                                               # a dark pluck
    out = np.zeros(n)
    for i in range(n):
        j = i % p
        out[i] = buf[j]
        buf[j] = 0.5 * (buf[j] + buf[(j + 1) % p]) * 0.9972
    t = _t(dur)
    thump = np.sin(2 * np.pi * (freq * 1.5 - 14 * np.minimum(t, 0.1) * 5) * t) * np.exp(-t * 22) * 0.9
    buzz = np.convolve(_rng.normal(0, 1, n), np.ones(3) / 3, mode="same") * np.exp(-t * 9) * 0.07 * hard
    out = out * np.exp(-t * 0.9) + thump + buzz
    k = int(0.004 * SR); out[:k] *= np.linspace(0, 1, k)
    return out / max(1e-9, np.abs(out).max()) * 0.9


def bendir(kind: str = "doum", power: float = 1.0) -> np.ndarray:
    """kind: doum (low centre hit), tak (high rim hit), roll (the buzzing snare string, a quick tremble)."""
    if kind == "doum":
        t = _t(0.55)
        body = np.sin(2 * np.pi * (96 - 40 * np.minimum(t / 0.12, 1)) * t) * np.exp(-t * 11)
        skin = _lp(_rng.normal(0, 1, len(t)), 6) * np.exp(-t * 55) * 0.35
        snare = (_rng.normal(0, 1, len(t)) - _lp(_rng.normal(0, 1, len(t)), 5)) * np.exp(-t * 28) * 0.1
        x = body + skin + snare
    elif kind == "tak":
        t = _t(0.25)
        x = np.sin(2 * np.pi * 210 * t) * np.exp(-t * 38) * 0.6 + (_rng.normal(0, 1, len(t)) - _lp(_rng.normal(0, 1, len(t)), 4)) * np.exp(-t * 34) * 0.45
    else:
        t = _t(0.7)
        rattle = (_rng.normal(0, 1, len(t)) - _lp(_rng.normal(0, 1, len(t)), 6)) * (0.5 + 0.5 * np.sin(2 * np.pi * 26 * t)) ** 2 * np.exp(-t * 4)
        x = rattle * 0.55 + np.sin(2 * np.pi * 88 * t) * np.exp(-t * 8) * 0.4
    return x * power / max(1e-9, np.abs(x).max()) * 0.95


def heartbeat(dur: float, bpm0: float = 52, bpm1: float = 128) -> np.ndarray:
    """The heartbeat, played on the bendir: a doum, then a softer one just after it; it speeds up. The schedule is the same as horror_sfx.heartbeat_times."""
    out = np.zeros(int(dur * SR)); t0 = 0.0
    doum, soft = bendir("doum"), bendir("doum", 0.55)
    while t0 < dur:
        for off, snd, g in ((0.0, doum, 1.0), (0.24, soft, 0.7)):
            i = int((t0 + off) * SR)
            if i + len(snd) < len(out):
                out[i:i + len(snd)] += snd * g
        t0 += 60.0 / (bpm0 + (bpm1 - bpm0) * min(1, t0 / dur))
    return out * 0.9


def qraqeb(dur: float, intensity: float = 1.0) -> np.ndarray:
    """Iron castanets in the 6/8 gnawa groove: pairs of bright clashes, then a gap. intensity 0..1 controls how many hits are played."""
    out = np.zeros(int(dur * SR)); beat = 0.31; pat = [1, 0.5, 0.8, 1, 0.5, 0.0]
    t0, k = 0.0, 0
    while t0 < dur - 0.2:
        g = pat[k % 6]
        if g > 0 and _rng.random() < 0.35 + 0.65 * intensity:
            n = int(0.14 * SR); tt = np.arange(n) / SR
            hit = _rng.normal(0, 1, n)
            hit = (hit - _lp(hit, 3)) * np.exp(-tt * 40)
            ring = (np.sin(2 * np.pi * 6200 * tt) + 0.7 * np.sin(2 * np.pi * 8700 * tt) + 0.5 * np.sin(2 * np.pi * 4300 * tt)) * np.exp(-tt * 70)
            snd = (hit * 0.6 + ring * 0.35) * g
            i = int(t0 * SR)
            if i + n < len(out):
                out[i:i + n] += snd
        t0 += beat; k += 1
    return out * 0.55


# the Hijaz-like mode on D: D Eb F# G A Bb C (the augmented second between Eb and F# is the sound that reads as "Arab")
_HIJAZ = [293.66, 311.13, 369.99, 392.0, 440.0, 466.16, 523.25]


def ney(notes: list[int], note_len: float = 1.6, gap: float = 0.25, seed: int = 3) -> np.ndarray:
    """A breathy end-blown flute phrase. notes are degrees of the Hijaz-like mode (0 = D). Slow breath attack, a late vibrato, air noise."""
    rng = np.random.default_rng(seed)
    parts = []
    for d in notes:
        f = _HIJAZ[d % 7] * (2 if d >= 7 else 1) * 0.5
        t = _t(note_len)
        vib = 1 + 0.006 * np.sin(2 * np.pi * 5.2 * t) * np.clip((t - 0.4) / 0.5, 0, 1)
        ph = 2 * np.pi * np.cumsum(f * vib) / SR
        tone = np.sin(ph) + 0.28 * np.sin(2 * ph) + 0.08 * np.sin(3 * ph)
        air = _lp(rng.normal(0, 1, len(t)), 3) - _lp(rng.normal(0, 1, len(t)), 40)
        env = np.minimum(t / 0.22, 1) * np.exp(-np.maximum(t - note_len * 0.55, 0) * 2.8)
        parts.append((tone * 0.7 + air * 0.35) * env)
        parts.append(np.zeros(int(gap * SR)))
    x = np.concatenate(parts)
    return _echo(x * 0.5)


# ---------------------------------------------------------------- phrases and beds
def guembri_line(dur: float, bpm: float = 54.0, seed: int = 5, root: float = 55.0) -> np.ndarray:
    """A sparse gnawa-style ostinato: the root, a minor third, the fourth - never fast, with long holes. Gains come from the caller's envelope."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(dur * SR)); step = 60.0 / bpm / 2
    cycle = [(1.0, 1.0), (1.0, 0.0), (1.0, 0.55), (1.189, 0.0), (1.0, 0.8), (1.335, 0.0), (1.0, 0.5), (1.0, 0.0)]
    t0, k = 0.0, 0
    while t0 < dur - 0.5:
        ratio, g = cycle[k % len(cycle)]
        if g > 0 and rng.random() < 0.9:
            snd = guembri(root * ratio, 1.6)
            i = int(t0 * SR)
            if i + len(snd) < len(out):
                out[i:i + len(snd)] += snd * g
        t0 += step; k += 1
    return out * 0.8


def night_air(dur: float, seed: int = 2) -> np.ndarray:
    """A medina at night: wind that moves through the courtyard, a few far crickets, nothing else."""
    rng = np.random.default_rng(seed)
    t = _t(dur); n = len(t)
    wind = _lp(rng.normal(0, 1, n), 60) - _lp(rng.normal(0, 1, n), 900)
    wind *= (0.55 + 0.45 * np.sin(2 * np.pi * 0.09 * t + 1.3)) ** 2 * 2.2
    cr = np.zeros(n)
    for _ in range(max(1, int(dur / 7))):                                    # a cricket: a train of tiny 4.3 kHz pulses, fading in and out
        s = int(rng.uniform(0, max(1, dur - 3)) * SR); L = int(rng.uniform(1.5, 3.2) * SR)
        tt = np.arange(min(L, n - s)) / SR
        pulses = (np.sin(2 * np.pi * 14 * tt) > 0.55) * np.sin(2 * np.pi * 4300 * tt)
        cr[s:s + len(tt)] += pulses * np.sin(np.pi * tt / max(tt[-1], 1e-6)) * 0.05
    return wind * 0.5 + cr


def drip(dur: float = 2.8) -> np.ndarray:
    """A drop falling into the well far below: a short falling blip, then a long cave echo."""
    t = _t(0.09)
    blip = np.sin(2 * np.pi * np.cumsum(1500 * np.exp(-t * 18) + 380) / SR) * np.exp(-t * 55)
    x = np.zeros(int(dur * SR)); x[: len(blip)] = blip
    return _echo(x, ((0.21, 0.55), (0.43, 0.38), (0.71, 0.27), (1.1, 0.18), (1.6, 0.1))) * 0.8


def slam(power: float = 1.0) -> np.ndarray:
    """The scare: a huge bendir doum, a gnawa crash of qraqeb, a guembri note slammed at the bottom, a short reversed swell into it."""
    L = int(2.2 * SR); out = np.zeros(L)
    d = bendir("doum"); out[: len(d)] += d * 1.3
    out[: len(d)] += bendir("roll")[: len(d)] * 0.4
    q = qraqeb(1.2, 1.0); out[: len(q)] += q * 1.1
    g = guembri(41.2, 2.0, hard=2.0); out[: len(g)] += g * 0.9
    return np.tanh(out * 1.1) * power


def ember_out(dur: float = 1.8) -> np.ndarray:
    """The end: one low guembri note, a last drip. Nothing else."""
    x = np.zeros(int(dur * SR))
    g = guembri(46.0, dur); x[: len(g)] += g * 0.9
    d = drip(1.8); i = int(0.9 * SR); x[i:i + len(d)] += d[: len(x) - i] * 0.5
    return x


# ================================================================ real recordings + the house and the street
# The recordings live in assets/sfx/kh_*.mp3|wav|ogg (downloaded by fetch_khbir_sounds.py: Mixkit License and CC0). They are used in the videos
# but never committed (assets/sfx/kh_* is git-ignored): the Mixkit licence allows use in a video, not redistribution.
from pathlib import Path as _P

_SFX = _P(__file__).parent / "assets" / "sfx"
_cache: dict = {}


def load(name: str) -> np.ndarray | None:
    """A recording as a mono float array at SR, peak-normalised; None if the file is not there."""
    if name in _cache:
        return _cache[name]
    files = sorted(_SFX.glob(f"kh_{name}.*"))
    if not files:
        _cache[name] = None
        return None
    import horror_sfx as hs
    a = hs._load_wav(files[0])
    _cache[name] = a / max(1e-9, np.abs(a).max()) if len(a) else None
    return _cache[name]


def _resample(x: np.ndarray, rate: float) -> np.ndarray:
    """rate < 1 = lower and slower (a bigger, angrier animal), rate > 1 = higher and faster."""
    idx = np.arange(0, len(x) - 1, rate)
    return np.interp(idx, np.arange(len(x)), x)


def _lowpass(x: np.ndarray, k: int) -> np.ndarray:
    return np.convolve(x, np.ones(k) / k, mode="same")


def fridge(dur: float, seed: int = 4) -> np.ndarray:
    """An old fridge in the next room, on Morocco's 50 Hz mains: a steady hum with its harmonics and a faint rattle, that switches off now and then with a
    thump and a slow spin-down, then clunks back on."""
    rng = np.random.default_rng(seed)
    t = _t(dur); n = len(t)
    hum = (np.sin(2 * np.pi * 50 * t) + 0.55 * np.sin(2 * np.pi * 100 * t + 0.4) + 0.3 * np.sin(2 * np.pi * 150 * t + 1.1) + 0.12 * np.sin(2 * np.pi * 250 * t))
    hum *= 1 + 0.05 * np.sin(2 * np.pi * 0.6 * t)
    rattle = (_lp(rng.normal(0, 1, n), 4) - _lp(rng.normal(0, 1, n), 60)) * (0.5 + 0.5 * np.sin(2 * np.pi * 0.23 * t + 2)) ** 3 * 0.18
    on = np.ones(n)
    cycle = 38.0                                               # seconds on, then a short off
    k = 0
    while True:
        off_at = (k + 1) * cycle - 3 + rng.uniform(-3, 3)
        if off_at >= dur - 1:
            break
        a, b = int(off_at * SR), int(min(dur, off_at + 6.0) * SR)
        fall = np.exp(-np.arange(b - a) / SR / 0.8)           # the motor spinning down
        on[a:b] = fall * 0.0 + np.where(np.arange(b - a) / SR < 0.9, fall, 0.0)
        thump = np.sin(2 * np.pi * 70 * _t(0.25)) * np.exp(-_t(0.25) * 20) * 1.2
        if a + len(thump) < n:
            hum[a:a + len(thump)] += thump
        c = int(min(n - 1, b - 1.2 * SR))                       # the compressor clunking back on
        if c + len(thump) < n:
            hum[c:c + len(thump)] += thump * 0.9
            on[c:] = np.minimum(1.0, 0.0 + np.arange(n - c) / SR / 0.6)
        k += 1
    return (hum + rattle) * on * 0.25


def clock(dur: float) -> np.ndarray:
    """The wall clock of an old house: a real pendulum recording, looped without a seam."""
    a = load("clock_pendulum")
    if a is None:
        return np.zeros(int(dur * SR))
    a = a[int(2 * SR): int(40 * SR)] if len(a) > 42 * SR else a
    xf = int(0.5 * SR); out = a.copy()
    while len(out) < dur * SR + xf:
        up = np.linspace(0, 1, xf); out[-xf:] = out[-xf:] * (1 - up) + a[:xf] * up
        out = np.concatenate([out, a[xf:]])
    return out[: int(dur * SR)] * 0.8


def dog_far(name: str = "bark_angry", distance: float = 0.8) -> np.ndarray:
    """A dog in another derb: the recording made dull (distance takes the highs first) and put in a big echoing street."""
    a = load("dog_" + name)
    if a is None:
        return np.zeros(int(0.5 * SR))
    x = _lowpass(a, int(3 + 10 * distance))
    pad = np.zeros(len(x) + int(1.4 * SR)); pad[: len(x)] = x
    return _echo(pad, ((0.19, 0.42), (0.41, 0.3), (0.72, 0.2), (1.1, 0.11))) * (1.0 - 0.45 * distance)


def dogs_pack(dur: float = 9.0) -> np.ndarray:
    """The street dogs set each other off: the pack recording, far away, with single barks answering from other directions."""
    out = np.zeros(int(dur * SR))
    h = load("dog_horde")
    if h is not None:
        x = _lowpass(h, 9) * 0.8
        out[: min(len(out), len(x))] += x[: len(out)]
    rng = np.random.default_rng(6)
    for t0 in (2.2, 4.6, 6.4):
        for nm in ("bark_angry", "bark_big", "bark_twice"):
            d = dog_far(nm, 0.9)
            i = int((t0 + rng.uniform(0, 0.6)) * SR)
            if i + len(d) < len(out):
                out[i:i + len(d)] += d * 0.5
                break
    k = int(0.4 * SR); out[:k] *= np.linspace(0, 1, k); out[-k:] *= np.linspace(1, 0, k)
    return _echo(out, ((0.3, 0.3), (0.7, 0.2)))


def dog_close(kind: str = "growl") -> np.ndarray:
    """A dog right outside the door."""
    a = load({"growl": "dog_growl_giant", "snarl": "dog_snarl", "bark": "dog_bark_angry"}.get(kind, "dog_growl_giant"))
    return a if a is not None else np.zeros(int(0.5 * SR))


def dog_runs_by(dur: float = 4.0) -> np.ndarray:
    """A dog running past in the alley: panting, a quick bark, gone. Returns a (n, 2) stereo array that moves from left to right."""
    n = int(dur * SR); mono = np.zeros(n)
    p = load("dog_pant_walk"); b = load("dog_bark_angry")
    if p is not None:
        x = _resample(p, 1.5)[: n]; mono[: len(x)] += x * np.hanning(len(x)) * 0.8
    if b is not None:
        i = int(dur * 0.45 * SR); seg = b[: n - i]; mono[i:i + len(seg)] += seg * 0.6
    pan = np.linspace(-1, 1, n)
    L, R = mono * np.sqrt((1 - pan) / 2), mono * np.sqrt((1 + pan) / 2)
    return np.stack([L, R], axis=1)


def cat_fight(dur: float = 7.0, seed: int = 3) -> np.ndarray:
    """Two cats at midnight on a roof or in the rubbish: hisses, long low yowls (real meows lowered and stretched into growls), a scuffle, one sudden shriek."""
    rng = np.random.default_rng(seed)
    out = np.zeros(int(dur * SR))
    pool = [x for x in (load("cat_pain_meow"), load("oga_cat_mewfood"), load("cat_angry_meow"), load("oga_cat_mewpurr2"), load("cat_hungry_meow"), load("oga_meow")) if x is not None]
    moan = load("cat_moan")
    if not pool:
        return out
    def hiss(L: float) -> np.ndarray:
        n = int(L * SR); w = rng.normal(0, 1, n); w = w - _lp(w, 3); env = np.sin(np.pi * np.arange(n) / n) ** 1.5
        return w * env * 0.5
    t = 0.2; cat = 0
    while t < dur - 1.6:
        rate = (0.62, 0.8)[cat % 2] * rng.uniform(0.95, 1.08)               # two different cats: one bigger and lower
        y = _resample(pool[rng.integers(len(pool))], rate)
        if moan is not None and rng.random() < 0.35:
            y = _resample(moan, 0.9)
        h = hiss(rng.uniform(0.25, 0.5)); i = int(t * SR)
        out[i:i + len(h)] += h[: len(out) - i]
        j = i + len(h) - int(0.05 * SR); seg = y[: len(out) - j]
        out[j:j + len(seg)] += seg * rng.uniform(0.6, 1.0) * np.linspace(1, 0.7, len(seg))
        t += rng.uniform(0.7, 1.5); cat += 1
    for _ in range(14):                                                       # scrabbling claws and a knocked-over can
        i = int(rng.uniform(0.3, dur - 0.5) * SR); n = int(rng.uniform(0.02, 0.07) * SR)
        out[i:i + n] += (rng.normal(0, 1, n) - _lp(rng.normal(0, 1, n), 5)) * np.exp(-np.arange(n) / n * 5) * 0.35
    i = int(rng.uniform(0.35, 0.6) * dur * SR); can = np.sin(2 * np.pi * 900 * _t(0.5)) * np.exp(-_t(0.5) * 14) * 0.25
    out[i:i + len(can)] += can
    k = int(0.1 * SR); out[:k] *= np.linspace(0, 1, k); out[-k:] *= np.linspace(1, 0, k)
    return _echo(_lowpass(out, 2), ((0.16, 0.3), (0.38, 0.2)))


def cat_single(kind: str = "meow") -> np.ndarray:
    """One cat in the dark: a drawn-out meow far down the alley."""
    a = load("cat_attention_meow") if kind == "meow" else load("oga_cat_softmew")
    if a is None:
        return np.zeros(int(0.5 * SR))
    return _echo(_lowpass(_resample(a, 0.85), 3), ((0.25, 0.35), (0.6, 0.2)))


def dawn(dur: float = 20.0) -> np.ndarray:
    """First light: birds, then a rooster, then another one answering from the next roof."""
    out = np.zeros(int(dur * SR))
    b = load("birds_morning_long")
    if b is not None:
        x = b[int(10 * SR): int(10 * SR) + len(out)] * 0.5
        out[: len(x)] += x * np.linspace(0, 1, len(x)) ** 1.5
    for nm, t0, g in (("rooster_morning", 2.0, 0.9), ("rooster_short", 7.5, 0.6), ("rooster_morning", 12.0, 0.5)):
        r = load(nm)
        if r is not None:
            i = int(t0 * SR)
            if i + len(r) < len(out):
                out[i:i + len(r)] += (_lowpass(r, 3) if g < 0.7 else r) * g
    k = int(0.8 * SR); out[-k:] *= np.linspace(1, 0, k)
    return out


# ---------------------------------------------------------------- the dread kit: hooves, a sub drone, close breathing (used by "ambience.dread" and per-scene cues)
def hoof(power: float = 1.0, seed: int = 0) -> np.ndarray:
    """One cloven hoof on wet asphalt: a hard dry crack, a woody body ring, a short alley echo. Nothing like a shoe."""
    rng = np.random.default_rng(100 + seed)
    t = _t(0.5); n = len(t)
    click = rng.normal(0, 1, n) * np.exp(-t * 900) * 0.9
    click -= _lp(click, 7)                                                    # keep only the sharp top
    ring = np.sin(2 * np.pi * (820 + 60 * rng.random()) * t) * np.exp(-t * 55) * 0.5 + np.sin(2 * np.pi * 1490 * t) * np.exp(-t * 80) * 0.22
    thump = np.sin(2 * np.pi * 95 * t) * np.exp(-t * 40) * 0.55
    h = (click + ring + thump) * power
    return _echo(h, ((0.11, 0.35), (0.24, 0.2), (0.43, 0.1)))


def hooves(dur: float, start: float = 0.15, end: float = 0.95, interval: float = 0.74, closer: bool = True, limp: float = 0.2, seed: int = 0) -> np.ndarray:
    """Hoof steps for `dur` seconds, an uneven gait (one foot heavier, a limp in the rhythm), louder toward the end when `closer`."""
    rng = np.random.default_rng(seed + 5)
    out = np.zeros(int(dur * SR) + SR)
    t = 0.0; k = 0
    while t < dur:
        g = (start + (end - start) * (t / max(dur, 1e-6))) if closer else end
        g *= 1.0 if k % 2 == 0 else 0.7                                       # left heavy, right light
        h = hoof(g, seed=k % 4)
        i = int(t * SR); out[i:i + len(h)] += h[: len(out) - i]
        t += interval * (1 + (limp if k % 2 else -limp * 0.5) + 0.06 * rng.standard_normal()); k += 1
    return out[: int(dur * SR)]


def hooves_run(dur: float = 2.6, seed: int = 1) -> np.ndarray:
    """Something that runs on hooves: fast, double-beat gallop, getting nearer."""
    out = np.zeros(int(dur * SR) + SR); t = 0.0; k = 0
    while t < dur:
        g = 0.35 + 0.65 * t / dur
        for j, off in enumerate((0.0, 0.11)):
            h = hoof(g * (1 if j == 0 else 0.75), seed=k + j); i = int((t + off) * SR); out[i:i + len(h)] += h[: len(out) - i]
        t += 0.31 - 0.09 * t / dur; k += 1
    return out[: int(dur * SR)]


def sub_drone(dur: float, seed: int = 3) -> np.ndarray:
    """A pressure you feel more than hear: two detuned sub tones beating slowly, with a thin cold air layer on top."""
    rng = np.random.default_rng(seed); t = _t(dur)
    low = np.sin(2 * np.pi * 38 * t) * 0.6 + np.sin(2 * np.pi * 40.6 * t) * 0.5
    air = (_lp(rng.normal(0, 1, len(t)), 6) - _lp(rng.normal(0, 1, len(t)), 40)) * 0.12
    return (low + air) * (0.7 + 0.3 * np.sin(2 * np.pi * 0.07 * t))


def whisper_close(seed: int = 0) -> np.ndarray | None:
    """A real whisper recording, brought close: boosted lows removed, a short room on it."""
    import horror_sfx as hs
    w = hs.pixabay("whisper", 4.2, 0.0, 0.25, pick=seed)
    if w is None:
        return None
    return _echo(w - _lp(w, 60), ((0.07, 0.25), (0.19, 0.12)))


def breath_close(dur: float = 5.0) -> np.ndarray | None:
    """Slow breathing right at the ear (a real recording)."""
    import horror_sfx as hs
    return hs.pixabay("unused_breath", dur, 0.4, 0.5)
