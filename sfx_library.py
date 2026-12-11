"""
sfx_library.py - sound effects on demand from Openverse (api.openverse.org, no key needed; it indexes Freesound and others).

    from sfx_library import fetch
    arr = fetch("dripping water cave", seconds=6)      # numpy mono float32 at music.SR, or None if nothing usable was found

Only CC0 (public domain) sounds are used, so there is no attribution duty and the videos stay monetisable. Every download is cached in assets/sfx/lib/
(the same query never hits the network twice) and written to assets/sfx/lib/CREDITS.md. Nothing here ever raises: no network = None, and the caller plays without it.

    python sfx_library.py "creepy whisper" "wet footsteps"      # search + download, print what was chosen
"""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import requests

from music import SR

LIB = Path(__file__).parent / "assets" / "sfx" / "lib"
API = "https://api.openverse.org/v1/audio/"
UA = {"User-Agent": "shorts-sfx/1.0"}
MIN_S, MAX_S = 1.0, 90.0           # ignore tiny clicks and whole albums


def _key(query: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", query.lower()).strip("_")[:40] + "_" + hashlib.md5(query.lower().encode()).hexdigest()[:6]


def search(query: str, n: int = 8) -> list[dict]:
    """CC0 candidates (best first). [] on any failure."""
    try:
        r = requests.get(API, params={"q": query, "license": "cc0", "page_size": 20, "mature": "false"}, headers=UA, timeout=25)
        r.raise_for_status()
        rows = r.json().get("results", [])
    except Exception:
        return []
    out = []
    for x in rows:
        sec = (x.get("duration") or 0) / 1000
        if MIN_S <= sec <= MAX_S and x.get("url") and x.get("license") == "cc0":
            out.append({"id": x["id"], "title": x.get("title", ""), "seconds": sec, "url": x["url"], "creator": x.get("creator") or "", "page": x.get("foreign_landing_url", "")})
    words = set(re.findall(r"[a-z]+", query.lower()))
    out.sort(key=lambda c: -len(words & set(re.findall(r"[a-z]+", c["title"].lower()))))        # titles that contain the query's words first (stable otherwise)
    return out[:n]


def _credit(query: str, c: dict) -> None:
    LIB.mkdir(parents=True, exist_ok=True)
    line = f"- \"{c['title']}\" by {c['creator'] or 'unknown'} - CC0 - {c['page']} (query: {query})\n"
    f = LIB / "CREDITS.md"
    if not f.exists() or line not in f.read_text(encoding="utf-8"):
        with f.open("a", encoding="utf-8") as fh:
            fh.write(line)


def download(query: str, pick: int = 0) -> Path | None:
    """The cached file for a query (downloads the `pick`-th candidate the first time)."""
    LIB.mkdir(parents=True, exist_ok=True)
    stem = LIB / f"{_key(query)}_{pick}"
    for ext in (".mp3", ".wav", ".ogg"):
        if stem.with_suffix(ext).exists():
            return stem.with_suffix(ext)
    cands = search(query)
    if not cands:
        return None
    c = cands[min(pick, len(cands) - 1)]
    try:
        data = requests.get(c["url"], headers=UA, timeout=60).content
    except Exception:
        return None
    ext = ".wav" if c["url"].lower().endswith(".wav") else ".ogg" if c["url"].lower().endswith(".ogg") else ".mp3"
    path = stem.with_suffix(ext)
    path.write_bytes(data)
    (stem.with_suffix(".json")).write_text(json.dumps({**c, "query": query}, ensure_ascii=False, indent=1), encoding="utf-8")
    _credit(query, c)
    return path


def fetch(query: str, seconds: float | None = None, start: float = 0.0, fade: float = 0.4, pick: int = 0) -> np.ndarray | None:
    """Mono float32 at SR, peak-normalised, sliced to `seconds` and faded. None if unavailable."""
    p = download(query, pick)
    if p is None:
        return None
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(p), "-f", "f32le", "-ac", "1", "-ar", str(SR), "-"], capture_output=True).stdout
    a = np.frombuffer(raw, dtype=np.float32).copy()[int(start * SR):]
    if seconds:
        a = a[: int(seconds * SR)]
    if not len(a) or not np.abs(a).max():
        return None
    a /= np.abs(a).max()
    k = min(int(fade * SR), len(a) // 2)
    if k:
        a[:k] *= np.linspace(0, 1, k); a[-k:] *= np.linspace(1, 0, k)
    return a


def loop(query: str, seconds: float, xfade: float = 1.0, fade: float = 1.5, pick: int = 0) -> np.ndarray | None:
    """A bed: the clip repeated with crossfades until it covers `seconds`."""
    a = fetch(query, None, 0.0, 0.0, pick)
    if a is None:
        return None
    target, xf = int(seconds * SR), min(int(xfade * SR), len(a) // 3)
    out = a.copy()
    while len(out) < target + xf:
        up = np.linspace(0, 1, xf); out[-xf:] = out[-xf:] * (1 - up) + a[:xf] * up
        out = np.concatenate([out, a[xf:]])
    out = out[:target]; k = min(int(fade * SR), len(out) // 2)
    out[:k] *= np.linspace(0, 1, k); out[-k:] *= np.linspace(1, 0, k)
    return out


if __name__ == "__main__":
    for q in sys.argv[1:]:
        cands = search(q)
        print(f"{q!r}: {len(cands)} CC0 candidates")
        for c in cands[:4]:
            print(f"   {c['seconds']:5.1f}s  {c['title'][:60]}  ({c['creator']})")
        p = download(q)
        print("   ->", p.name if p else "nothing downloaded")
