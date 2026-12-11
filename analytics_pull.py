"""
analytics_pull.py - every post on every platform, with its views, matched to the SCP episode it belongs to.

Reads the platforms directly (YouTube Data API, Instagram + Facebook Graph API with the Page token), so episodes that were posted by hand are included too.
TikTok has no read access, so its numbers come from data/manual_metrics.json ({"tiktok": {"ep01": 75, ...}}).

    python analytics_pull.py            pull now, save data/analytics_snapshot.json, append to data/analytics_history.jsonl, print a summary
"""

import datetime as dt
import json
import re
import sys
import time
from pathlib import Path

import requests

BASE = Path(__file__).parent
DATA = BASE / "data"
SNAP, HIST, MANUAL = DATA / "analytics_snapshot.json", DATA / "analytics_history.jsonl", DATA / "manual_metrics.json"
SLUG = "foundation-tapes"
GRAPH = "https://graph.facebook.com/v25.0"
PLATFORMS = ["youtube", "instagram", "facebook", "tiktok"]
TTL = 600


def _episodes() -> list[dict]:
    """Every episode with its SCP number and posting time."""
    sj = json.loads((BASE / "stories" / SLUG / "series.json").read_text(encoding="utf-8"))
    out = []
    for i, a in enumerate(sj.get("arc", []), 1):
        d = BASE / "stories" / SLUG / "episodes" / f"ep{i:02d}"
        posted, story = {}, {}
        try:
            posted = json.loads((d / "posted.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        try:
            story = json.loads((d / "story.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        res = posted.get("results", {}) or {}
        ids = {}
        for k, v in res.items():
            base = k.split("_")[0]
            if isinstance(v, dict) and v.get("id") and base in ("youtube", "instagram", "facebook"):
                ids.setdefault(base, set()).add(str(v["id"]))
        out.append({"ep": f"ep{i:02d}", "n": i, "ids": {k: sorted(v) for k, v in ids.items()}, "scp": str(a.get("scp", "")).lstrip("0") or "0", "title": story.get("title", ""), "at": posted.get("at", ""),
                    "style": story.get("audio_style", "old"), "ending": story.get("ending") or ("effect_whisper" if story.get("audio_style") == "calm" else "")})
    return out


def _ts(s: str) -> float | None:
    try:
        t = dt.datetime.fromisoformat(s.replace("Z", "+00:00").replace("+0000", "+00:00"))
        return (t if t.tzinfo else t.astimezone()).timestamp()
    except (ValueError, AttributeError):
        return None


def _youtube() -> list[dict]:
    try:
        from upload_youtube import get_authenticated_service
        yt = get_authenticated_service()
        pl = yt.channels().list(part="contentDetails", mine=True).execute()["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        ids, tok = [], None
        for _ in range(8):
            r = yt.playlistItems().list(part="contentDetails", playlistId=pl, maxResults=50, pageToken=tok).execute()
            ids += [i["contentDetails"]["videoId"] for i in r["items"]]
            tok = r.get("nextPageToken")
            if not tok:
                break
        ids = list(dict.fromkeys(ids))
        out = []
        for i in range(0, len(ids), 50):
            for v in yt.videos().list(part="snippet,statistics,status", id=",".join(ids[i:i + 50])).execute().get("items", []):
                st = v.get("statistics", {})
                out.append({"platform": "youtube", "id": v["id"], "text": v["snippet"]["title"], "at": v["snippet"]["publishedAt"], "url": f"https://youtube.com/shorts/{v['id']}",
                            "views": int(st.get("viewCount", 0)), "likes": int(st.get("likeCount", 0)), "comments": int(st.get("commentCount", 0)), "private": v["status"].get("privacyStatus") == "private"})
        return out
    except Exception as e:
        print(f"[analytics] YouTube unavailable: {str(e)[:120]}")
        return []


def _token() -> tuple[str, str, str]:
    from social_common import env
    return env("FACEBOOK_PAGE_ACCESS_TOKEN"), env("INSTAGRAM_USER_ID"), env("FACEBOOK_PAGE_ID")


def _paged(url: str, params: dict, limit_pages: int = 6) -> list[dict]:
    out = []
    for _ in range(limit_pages):
        r = requests.get(url, params=params, timeout=30)
        if r.status_code != 200:
            print(f"[analytics] {url.split('/')[-1]} -> HTTP {r.status_code}: {r.text[:140]}")
            break
        j = r.json()
        out += j.get("data", [])
        url, params = j.get("paging", {}).get("next"), {}
        if not url:
            break
    return out


def _instagram() -> list[dict]:
    tok, ig, _ = _token()
    if not tok or not ig:
        return []
    rows = _paged(f"{GRAPH}/{ig}/media", {"fields": "id,caption,timestamp,permalink,media_product_type,like_count,comments_count", "limit": 50, "access_token": tok})
    out = []
    for m in rows:
        views = 0
        try:
            r = requests.get(f"{GRAPH}/{m['id']}/insights", params={"metric": "views", "access_token": tok}, timeout=30).json()
            views = int(r["data"][0]["values"][0]["value"])
        except (KeyError, IndexError, ValueError, TypeError):
            pass
        out.append({"platform": "instagram", "id": m["id"], "text": m.get("caption", ""), "at": m.get("timestamp", ""), "url": m.get("permalink", ""), "views": views,
                    "likes": int(m.get("like_count") or 0), "comments": int(m.get("comments_count") or 0)})
    return out


def _facebook() -> list[dict]:
    tok, _, pg = _token()
    if not tok or not pg:
        return []
    rows = _paged(f"{GRAPH}/{pg}/video_reels", {"fields": "id,description,created_time,views,permalink_url", "limit": 50, "access_token": tok})
    return [{"platform": "facebook", "id": m["id"], "text": m.get("description", ""), "at": m.get("created_time", ""), "url": "https://www.facebook.com" + (m.get("permalink_url") or ""),
             "views": int(m.get("views") or 0), "likes": 0, "comments": 0} for m in rows]


def _words(text: str) -> set:
    return {w for w in re.findall(r"[a-z]{4,}", re.sub(r"scp[-\s]?\d+", " ", (text or "").lower())) if w not in {"that", "with", "this", "from", "have", "were", "what", "your", "they", "their", "there", "foundation", "tape", "tapes"}}


def _match(posts: list[dict], eps: list[dict]) -> None:
    """Gives each post an "ep". 1) the id we saved when posting, 2) the SCP number in its text (nearest in time when a number was made twice), 3) the words of the episode title."""
    by_id = {(pl, i): e["ep"] for e in eps for pl, ids in e["ids"].items() for i in ids}
    try:                                                                                  # hand-made fixes: {"youtube:<video id>": "ep04"}
        for k, ep in json.loads((DATA / "analytics_overrides.json").read_text(encoding="utf-8")).items():
            by_id[tuple(k.split(":", 1))] = ep
    except (OSError, ValueError):
        pass
    for p in posts:
        if (p["platform"], p["id"]) in by_id:
            p["ep"] = by_id[(p["platform"], p["id"])]
            continue
        t = _ts(p["at"])
        nums = set(re.findall(r"SCP[-\s]?0*(\d{1,4})", p["text"], re.I))
        cands = [e for e in eps if e["scp"] in nums]
        if not cands:                                                 # no SCP number in the text: the episode title's words (at least two in common)
            tw = _words(p["text"])
            scored = [(len(tw & _words(e["title"])), e) for e in eps]
            best = max(scored, key=lambda x: x[0])
            cands = [best[1]] if best[0] >= 2 else []
        if len(cands) > 1 and t:
            cands.sort(key=lambda e: abs((_ts(e["at"]) or 0) - t))
        p["ep"] = cands[0]["ep"] if cands else None


def pull() -> dict:
    eps = _episodes()
    posts = _youtube() + _instagram() + _facebook()
    _match(posts, eps)
    unmatched = [p for p in posts if not p["ep"]]
    posts = [p for p in posts if p["ep"]]                              # the channel also holds unrelated videos; only episodes are kept
    try:
        man = json.loads(MANUAL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        man = {}
    now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    snap = {"at": now, "unmatched": len(unmatched), "episodes": eps, "posts": posts, "manual": {p: man.get(p, {}) for p in PLATFORMS}}
    DATA.mkdir(exist_ok=True)
    SNAP.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
    with HIST.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"at": now, "posts": {f"{p['platform']}:{p['id']}": p["views"] for p in posts}}) + "\n")
    return snap


def load(force: bool = False) -> dict:
    try:
        snap = json.loads(SNAP.read_text(encoding="utf-8"))
        if not force and time.time() - (_ts(snap["at"]) or 0) < TTL:
            return snap
    except (OSError, ValueError, KeyError):
        pass
    return pull()


def _manual() -> dict:
    try:
        return json.loads(MANUAL.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def set_manual(platform: str, ep: str, views: int | None) -> None:
    """Types in a number the APIs cannot give us (TikTok per video). None removes it."""
    man = _manual()
    man.setdefault(platform, {})
    if views is None:
        man[platform].pop(ep, None)
    else:
        man[platform][ep] = int(views)
    MANUAL.write_text(json.dumps(man, indent=1), encoding="utf-8")


def table(snap: dict) -> list[dict]:
    """One row per episode: the best (public) number per platform."""
    rows = []
    for e in snap["episodes"]:
        v, n = {}, {}
        for p in snap["posts"]:
            if p["ep"] == e["ep"] and not p.get("private"):
                v[p["platform"]] = max(v.get(p["platform"], 0), p["views"])
                n[p["platform"]] = n.get(p["platform"], 0) + 1
        tt = (_manual().get("tiktok") or {}).get(e["ep"])
        if tt is not None:
            v["tiktok"] = int(tt)
        rows.append({**e, "views": v, "total": sum(v.values())})
    return rows


if __name__ == "__main__":
    s = pull()
    print(f"{len(s['posts'])} episode posts pulled ({s['unmatched']} other videos ignored)")
    for r in table(s):
        print(f"{r['ep']} SCP-{r['scp']:>4} {r['style']:5} yt={r['views'].get('youtube','-'):>4} ig={r['views'].get('instagram','-'):>4} fb={r['views'].get('facebook','-'):>4} tt={r['views'].get('tiktok','-'):>4}")
