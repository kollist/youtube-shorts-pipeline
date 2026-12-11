"""
tiktok_content_import.py - TikTok Studio's Content export (zip with Content.csv: one row per post) -> episode numbers in data/manual_metrics.json

    python tiktok_content_import.py ~/Downloads/Content_foundationtapes.zip           # show the matches, change nothing
    python tiktok_content_import.py ~/Downloads/Content_foundationtapes.zip --save    # write them

The export only lists the top posts (15 of 26 for this account), so episodes missing from it keep whatever number was typed in before.
A post is matched to an episode by the SCP number in its caption, else by the words its caption shares with the episode's script; when two episodes tie (the same SCP twice),
the one posted nearest in time wins. Anything that does not match clearly is listed and never saved.
"""
import csv
import datetime as dt
import io
import json
import re
import sys
import zipfile
from pathlib import Path

import analytics_pull as ap

STOP = {"that", "with", "this", "from", "have", "were", "what", "your", "they", "their", "there", "would", "would", "about", "after", "into", "when", "then", "than", "them", "never",
        "foundation", "scp", "tape", "tapes", "follow", "does", "only", "just", "before", "until", "even", "back", "still", "every", "inside", "behind"}


def _words(text: str) -> set:
    return {w for w in re.findall(r"[a-z]{4,}", (text or "").lower()) if w not in STOP}


def _episode_texts() -> list[dict]:
    out = []
    for e in ap._episodes():
        d = ap.BASE / "stories" / ap.SLUG / "episodes" / e["ep"]
        try:
            s = json.loads((d / "story.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            s = {}
        text = " ".join([s.get("title", ""), s.get("post_caption", "")] + [l.get("text", "") for sc in s.get("scenes", []) for l in sc.get("lines", [])])
        out.append({**e, "words": _words(text)})
    return out


def read_posts(path: str) -> list[dict]:
    p = Path(path).expanduser()
    if p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".csv") and not n.startswith("__"))
            text = z.read(name).decode("utf-8-sig")
    else:
        text = p.read_text(encoding="utf-8-sig")
    year = dt.date.today().year
    rows = []
    for r in csv.DictReader(io.StringIO(text)):
        try:
            when = dt.datetime.strptime(f"{r['Post time']} {year}", "%B %d %Y").date()
        except ValueError:
            when = None
        rows.append({"title": r["Video title"], "link": r["Video link"], "date": when, "views": int(r["Total views"]), "likes": int(r["Total likes"])})
    return rows


def match(posts: list[dict]) -> tuple[list[dict], list[dict]]:
    eps = _episode_texts()
    good, unsure = [], []
    for p in posts:
        nums = set(re.findall(r"SCP[-\s]?0*(\d{1,4})", p["title"], re.I))
        cands = [e for e in eps if e["scp"] in nums]
        how = "scp number"
        if not cands:
            tw = _words(p["title"])
            scored = sorted(((len(tw & e["words"]), e) for e in eps), key=lambda x: -x[0])
            top = scored[0][0]
            cands, how = ([e for s, e in scored if s == top] if top >= 2 else []), f"{top} shared words"
        if len(cands) > 1 and p["date"]:                           # the same SCP made twice: the nearer posting date
            def gap(e):
                try:
                    return abs((dt.date.fromisoformat(e["at"][:10]) - p["date"]).days)
                except ValueError:
                    return 999
            cands.sort(key=gap); how += ", nearest date"
        (good if cands else unsure).append({**p, "ep": cands[0]["ep"] if cands else None, "scp": cands[0]["scp"] if cands else None, "how": how})
    return good, unsure


if __name__ == "__main__":
    posts = read_posts(sys.argv[1])
    good, unsure = match(posts)
    seen = {}
    for g in good:
        seen.setdefault(g["ep"], []).append(g)
    for g in sorted(good, key=lambda x: x["ep"]):
        dup = " <-- two posts match this episode" if len(seen[g["ep"]]) > 1 else ""
        print(f"{g['ep']} SCP-{g['scp']:<5} {g['views']:>4} views  {str(g['date'])[5:]}  [{g['how']}]  {g['title'][:55]}{dup}")
    for u in unsure:
        print(f"??  no match  {u['views']:>4} views  {u['title'][:60]}")
    print(f"{len(good)} matched, {len(unsure)} not matched; episodes with no TikTok row: {[e['ep'] for e in ap._episodes() if e['ep'] not in seen]}")
    if "--save" in sys.argv and not unsure and all(len(v) == 1 for v in seen.values()):
        for ep, v in seen.items():
            ap.set_manual("tiktok", ep, v[0]["views"])
        print("saved")
    elif "--save" in sys.argv:
        print("NOT saved: fix the unmatched / doubled ones first")
