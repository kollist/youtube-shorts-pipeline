"""
tracker.py - how the posts are doing, per account, straight from Instagram and Facebook (the Graph API; both give views, likes, comments, shares).
TikTok is missing on purpose: clips go there as drafts you publish by hand, and the app has no read access to a draft's numbers.
Each post is matched to our own logs (by its title) to add the hook type / source the platforms know nothing about.
"""
import json
import re
import time
from pathlib import Path

import requests

import accounts
from social_common import env

GRAPH = "https://graph.facebook.com/v25.0"
BASE = Path(__file__).parent
_cache: dict = {"at": 0.0, "data": None}
TTL = 120


def _our_meta() -> dict:
    """title -> {hook_mechanic, source, streamer} from the post logs."""
    out: dict = {}
    for name in ("social_log.jsonl", "upload_log.jsonl"):
        try:
            for line in (BASE / name).read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if r.get("title") and r.get("hook_mechanic"):
                    out[r["title"].strip().lower()] = {k: r.get(k) for k in ("hook_mechanic", "source", "streamer")}
        except OSError:
            pass
    return out


def _get(path: str, token: str, **params) -> dict:
    r = requests.get(f"{GRAPH}/{path}", params={**params, "access_token": token}, timeout=30)
    return r.json()


def _instagram(acct: str, limit: int) -> list[dict]:
    token, ig = env("FACEBOOK_PAGE_ACCESS_TOKEN"), env("INSTAGRAM_USER_ID")
    if not (token and ig):
        return []
    media = _get(f"{ig}/media", token, fields="id,caption,timestamp,permalink,media_type", limit=limit).get("data", [])
    rows = []
    for m in media:
        if m.get("media_type") != "VIDEO":
            continue
        ins = _get(f"{m['id']}/insights", token, metric="views,reach,likes,comments,shares,saved,ig_reels_avg_watch_time")
        v = {d["name"]: (d.get("values") or [{}])[0].get("value") for d in ins.get("data", [])}
        rows.append({"account": acct, "platform": "instagram", "id": m["id"], "title": (m.get("caption") or "").split("\n")[0].strip(),
                     "posted_at": m.get("timestamp"), "url": m.get("permalink"), "views": v.get("views"), "reach": v.get("reach"), "likes": v.get("likes"),
                     "comments": v.get("comments"), "shares": v.get("shares"), "saved": v.get("saved"),
                     "avg_watch_s": round(v["ig_reels_avg_watch_time"] / 1000, 1) if v.get("ig_reels_avg_watch_time") else None})
    return rows


def _facebook(acct: str, limit: int) -> list[dict]:
    token, page = env("FACEBOOK_PAGE_ACCESS_TOKEN"), env("FACEBOOK_PAGE_ID")
    if not (token and page):
        return []
    reels = _get(f"{page}/video_reels", token, fields="id,description,created_time,views,length,permalink_url", limit=limit).get("data", [])
    return [{"account": acct, "platform": "facebook", "id": r["id"], "title": (r.get("description") or "").split("\n")[0].strip(),
             "posted_at": r.get("created_time"), "url": r.get("permalink_url") or f"https://www.facebook.com/reel/{r['id']}", "views": r.get("views"),
             "length_s": r.get("length")} for r in reels]


def collect(limit: int = 12, force: bool = False) -> dict:
    if not force and _cache["data"] and time.time() - _cache["at"] < TTL:
        return _cache["data"]
    meta = _our_meta()
    rows, errors = [], []
    for a in accounts.list_accounts():
        with accounts.use(a["id"]):
            for fn in (_instagram, _facebook):
                try:
                    for r in fn(a["id"], limit):
                        r["account_label"] = a["label"]
                        r.update({k: v for k, v in (meta.get(re.sub(r"\s+", " ", r["title"]).lower()) or {}).items() if v})
                        rows.append(r)
                except Exception as e:                                   # one account/platform failing must not hide the rest
                    errors.append(f"{a['label']} / {fn.__name__.strip('_')}: {e}")
    rows.sort(key=lambda r: r.get("posted_at") or "", reverse=True)
    by_hook: dict = {}
    for r in rows:
        if r.get("hook_mechanic") and r.get("views") is not None:
            b = by_hook.setdefault(r["hook_mechanic"], {"n": 0, "views": 0})
            b["n"] += 1; b["views"] += r["views"]
    data = {"rows": rows, "errors": errors,
            "by_hook": sorted(({"hook_mechanic": k, "posts": b["n"], "avg_views": round(b["views"] / b["n"], 1)} for k, b in by_hook.items()),
                              key=lambda x: -x["avg_views"]),
            "fetched_at": time.strftime("%H:%M:%S")}
    _cache.update(at=time.time(), data=data)
    return data
