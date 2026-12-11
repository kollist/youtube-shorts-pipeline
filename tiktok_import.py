"""
tiktok_import.py - TikTok Studio's "Overview" export (a zip with Overview.csv: one row per day) -> data/tiktok_daily.json

    python tiktok_import.py ~/Downloads/Overview_2025-11-17_...zip

The file has no year in its date labels; the first day is taken from the file name (Overview_<first day>_<id>_<account>.zip) and every row after it is the next day.
It is the whole account per day, not per video: it gives the total and the shape over time, not which episode earned what.
"""
import csv
import datetime as dt
import io
import json
import re
import sys
import zipfile
from pathlib import Path

OUT = Path(__file__).parent / "data" / "tiktok_daily.json"


def load(path: str) -> dict:
    p = Path(path).expanduser()
    if p.suffix.lower() == ".zip":
        with zipfile.ZipFile(p) as z:
            name = next(n for n in z.namelist() if n.lower().endswith(".csv") and "/" not in n.strip("/") and not n.startswith("__"))
            text = z.read(name).decode("utf-8-sig")
    else:
        text = p.read_text(encoding="utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    m = re.search(r"(\d{4}-\d{2}-\d{2})", p.name)
    if not m or not rows:
        raise SystemExit("Could not find the first day in the file name, or the file is empty.")
    day0 = dt.date.fromisoformat(m.group(1))
    days = []
    for i, r in enumerate(rows):
        d = day0 + dt.timedelta(days=i)
        if d.strftime("%B %-d") != r["Date"].replace("  ", " ").strip() and d.strftime("%B %d") != r["Date"].strip():
            raise SystemExit(f"Row {i + 1} says '{r['Date']}' but the file name puts it on {d} - the file is not a plain daily export.")
        days.append({"date": d.isoformat(), "views": int(r["Video Views"]), "profile": int(r["Profile Views"]), "likes": int(r["Likes"]),
                     "comments": int(r["Comments"]), "shares": int(r["Shares"])})
    live = [d for d in days if d["views"]]
    out = {"imported": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "source": p.name, "from": days[0]["date"], "to": days[-1]["date"], "days": live,
           "total_views": sum(d["views"] for d in days), "total_likes": sum(d["likes"] for d in days), "total_comments": sum(d["comments"] for d in days)}
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    return out


if __name__ == "__main__":
    o = load(sys.argv[1])
    print(f"{o['from']} to {o['to']}: {o['total_views']} views, {o['total_likes']} likes on {len(o['days'])} days with views -> {OUT}")
