"""
server.py
Web UI for the pipeline: run it from a browser instead of the CLI, watch
each step's output stream in live as it runs, and upload finished clips to
YouTube individually once they land in the clips panel.

Usage:
    ./venv/bin/python server.py
    -> open http://localhost:8000
"""

import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
from base64 import b64decode
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

load_dotenv()

import series as series_mod
import shots as shots_mod
from performance import compute_breakdowns
import accounts
from social_post import MODULES as SOCIAL_MODULES, platform_status, post_clip
from pipeline import annotate_clips, run_pipeline
from select_clips import (
    DEFAULT_MAX_DURATION,
    DEFAULT_MIN_DURATION,
    MODEL_FALLBACK_CHAIN,
    build_performance_hint,
    build_stream_system_prompt,
    build_system_prompt,
    build_user_prompt,
    load_transcript,
    parse_clips_json,
    save_plan,
    validate_clips,
)
from transcribe import transcribe as run_transcribe, save_transcript
from cut_clips import make_split_screen_variant, process_all_clips
from upload_youtube import upload_from_meta_file, YouTubeUploadLimitExceeded
from token_budget import all_usage_today
from clip_log import read_log
from discover import STREAMER_CHANNELS, discover, discover_filler_candidates, discover_streams
from youtube_analytics import fetch_video_stats, get_channel_stats
from queue_daily import SUPPORTED_EXTENSIONS, run_daily_queue
from download import download_video
from run_control import RunCancelled

BASE_DIR = Path(__file__).parent
INPUT_DIR = BASE_DIR / "input"
OUTPUT_DIR = BASE_DIR / "output"
TRANSCRIPTS_DIR = BASE_DIR / "transcripts"
CLIPS_DIR = BASE_DIR / "clips"
FILLER_DIR = BASE_DIR / "filler"
INPUT_THUMB_DIR = INPUT_DIR / ".thumbnails"
FILLER_THUMB_DIR = FILLER_DIR / ".thumbnails"
INPUT_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)
TRANSCRIPTS_DIR.mkdir(exist_ok=True)
CLIPS_DIR.mkdir(exist_ok=True)
FILLER_DIR.mkdir(exist_ok=True)
INPUT_THUMB_DIR.mkdir(exist_ok=True)
FILLER_THUMB_DIR.mkdir(exist_ok=True)

# HTTP Basic Auth for the whole app - there's otherwise no login of any kind,
# and this server is meant to also be reachable through a public tunnel (see
# run_public_tunnel.sh), so it can't be left wide open to anyone with the
# link. Credentials persist in .env (gitignored) so they survive restarts;
# generated once on first run if not already set.
WEB_UI_USERNAME = os.environ.get("WEB_UI_USERNAME", "admin")
WEB_UI_PASSWORD = os.environ.get("WEB_UI_PASSWORD")
if not WEB_UI_PASSWORD:
    WEB_UI_PASSWORD = secrets.token_urlsafe(9)
    with (BASE_DIR / ".env").open("a") as f:
        f.write(f"\nWEB_UI_USERNAME={WEB_UI_USERNAME}\nWEB_UI_PASSWORD={WEB_UI_PASSWORD}\n")
    print(f"[server] Generated web UI login - username: {WEB_UI_USERNAME}  password: {WEB_UI_PASSWORD}")
    print("[server] Saved to .env - reuse these to log back in next time.")


class BasicAuthMiddleware:
    """Raw ASGI (not BaseHTTPMiddleware) so it can also gate the /ws
    WebSocket handshake, not just regular HTTP requests."""

    def __init__(self, app, username: str, password: str):
        self.app = app
        self.username = username
        self.password = password

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        if self._is_valid(headers.get(b"authorization")):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http":
            response = Response(
                "Authentication required",
                status_code=401,
                headers={"WWW-Authenticate": 'Basic realm="Shorts Pipeline"'},
            )
            await response(scope, receive, send)
        else:
            await receive()  # consume websocket.connect before closing
            await send({"type": "websocket.close", "code": 4401})

    def _is_valid(self, auth_header) -> bool:
        if not auth_header or not auth_header.startswith(b"Basic "):
            return False
        try:
            username, _, password = b64decode(auth_header[6:]).decode().partition(":")
        except Exception:
            return False
        return secrets.compare_digest(username, self.username) and secrets.compare_digest(password, self.password)


app = FastAPI()
app.add_middleware(BasicAuthMiddleware, username=WEB_UI_USERNAME, password=WEB_UI_PASSWORD)
series_mod.STORIES_DIR.mkdir(exist_ok=True)
app.mount("/media/stories", StaticFiles(directory=series_mod.STORIES_DIR), name="stories-media")
app.mount("/media/output", StaticFiles(directory=OUTPUT_DIR), name="output-media")
app.mount("/media/input-thumbnails", StaticFiles(directory=INPUT_THUMB_DIR), name="input-thumbnails")
app.mount("/media/filler-thumbnails", StaticFiles(directory=FILLER_THUMB_DIR), name="filler-thumbnails")


class RevalidatingStaticFiles(StaticFiles):
    """Dashboard files change as the app is edited, and a browser's default
    heuristic cache can keep serving an old app.js after a normal refresh -
    buttons then run stale code with no visible error. no-cache makes the
    browser check on every load (a cheap 304 when nothing changed)."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


app.mount("/static", RevalidatingStaticFiles(directory=BASE_DIR / "web_static"), name="static")

run_lock = threading.Lock()


class RunState:
    """Server-side record of the in-progress (or just-finished) run, so a
    page reload - or a second tab - can catch up on what already happened
    and keep watching, instead of the browser's only knowledge of a run
    being tied to the one WebSocket connection that started it."""

    def __init__(self):
        self.active = False
        self.log: list[dict] = []
        self.subscribers: list[asyncio.Queue] = []
        self.cancel_event = threading.Event()

    def start(self):
        self.active = True
        self.log = []
        self.cancel_event.clear()

    def push(self, msg: dict):
        self.log.append(msg)
        for q in self.subscribers:
            q.put_nowait(msg)

    def finish(self):
        self.active = False


run_state = RunState()


class LineStreamer:
    """File-like object that tees writes to the real stdout while also
    recording completed lines into the shared RunState (which fans them out
    to every connected subscriber, not just the one that started the run)."""

    def __init__(self, loop: asyncio.AbstractEventLoop, state: RunState):
        self._loop = loop
        self._state = state
        self._buf = ""

    def write(self, s: str) -> int:
        sys.__stdout__.write(s)
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._loop.call_soon_threadsafe(self._state.push, {"type": "log", "line": line})
        return len(s)

    def flush(self):
        sys.__stdout__.flush()


@app.get("/")
async def index():
    """The page itself, with every /static/ file tagged by its last-modified time
    (style.css?v=...). The tag changes whenever a file changes, so a browser can never
    keep showing an old design or old buttons from its saved copy."""
    static = BASE_DIR / "web_static"
    html = (static / "index.html").read_text(encoding="utf-8")

    def tag(match: re.Match) -> str:
        name = match.group(2)
        try:
            return f'{match.group(1)}/static/{name}?v={int((static / name).stat().st_mtime)}"'
        except OSError:
            return match.group(0)

    html = re.sub(r'((?:href|src)=")/static/([\w.\-]+)"', tag, html)
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


def _ensure_thumbnail(video_path: Path, thumb_dir: Path = INPUT_THUMB_DIR) -> str:
    """Fast-seek a frame out of a local video and cache it, so the Input/Filler
    tabs don't re-run ffmpeg on every request - only for files that don't have
    a cached thumbnail yet, or whose source file changed since."""
    thumb_path = thumb_dir / f"{video_path.stem}.jpg"
    if thumb_path.exists() and thumb_path.stat().st_mtime >= video_path.stat().st_mtime:
        return thumb_path.name

    cmd = [
        "ffmpeg", "-y",
        "-ss", "1",
        "-i", str(video_path),
        "-vframes", "1",
        "-vf", "scale=320:-1",
        str(thumb_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg thumbnail failed for {video_path}:\n{result.stderr[-500:]}")
    return thumb_path.name


def _list_input_files() -> list[dict]:
    files = []
    for path in sorted(INPUT_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        try:
            thumb_name = _ensure_thumbnail(path)
            thumbnail = f"/media/input-thumbnails/{thumb_name}"
        except Exception as e:
            print(f"[server] Could not generate thumbnail for {path.name}: {e}")
            thumbnail = None
        transcript_path = TRANSCRIPTS_DIR / f"{path.stem}.json"
        plan_path = CLIPS_DIR / f"{path.stem}_plan.json"
        plan_clip_count = None
        if plan_path.exists():
            try:
                with open(plan_path, "r", encoding="utf-8") as f:
                    plan_clip_count = len(json.load(f))
            except (json.JSONDecodeError, OSError):
                plan_clip_count = None

        # A transcript saved before word-level timestamps were added has no
        # "words" field - cutting straight from a plan (which never
        # re-transcribes) would silently fall back to full-sentence captions
        # for a file like that, so the Manage modal needs to know to warn
        # about it rather than just going quiet on the karaoke style.
        has_word_level_transcript = False
        if transcript_path.exists():
            try:
                with open(transcript_path, "r", encoding="utf-8") as f:
                    has_word_level_transcript = any(seg.get("words") for seg in json.load(f))
            except (json.JSONDecodeError, OSError):
                has_word_level_transcript = False

        files.append({
            "filename": path.name,
            "stem": path.stem,
            "path": str(path),
            "size_mb": round(path.stat().st_size / (1024 * 1024), 1),
            "thumbnail": thumbnail,
            "has_transcript": transcript_path.exists(),
            "has_word_level_transcript": has_word_level_transcript,
            "plan_clip_count": plan_clip_count,
        })
    return files


@app.get("/api/input-files")
async def input_files():
    """Video files already sitting in input/ - from a past download, or
    dropped in manually - so they can be run without fetching them again."""
    loop = asyncio.get_event_loop()
    files = await loop.run_in_executor(None, _list_input_files)
    return {"files": files}


def _delete_input_file(path: Path) -> None:
    """Removes a video from input/ along with everything keyed off its stem -
    the cached thumbnail, transcript, and clip plan - since none of those mean
    anything once the source video is gone. Clips already cut to output/ are
    left alone, same as clear_all_clips leaves the source video untouched the
    other way around."""
    stem = path.stem
    path.unlink()
    thumb_path = INPUT_THUMB_DIR / f"{stem}.jpg"
    if thumb_path.exists():
        thumb_path.unlink()
    transcript_path = TRANSCRIPTS_DIR / f"{stem}.json"
    if transcript_path.exists():
        transcript_path.unlink()
    plan_path = CLIPS_DIR / f"{stem}_plan.json"
    if plan_path.exists():
        plan_path.unlink()
    for sidecar in (path.with_suffix(".source.json"), TRANSCRIPTS_DIR / f"{stem}.windows.json"):
        if sidecar.exists():
            sidecar.unlink()


@app.delete("/api/input-files/{filename}")
async def delete_input_file(filename: str):
    path = INPUT_DIR / Path(filename).name  # strip any directory components
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found.")
    _delete_input_file(path)
    return {"deleted": filename}


@app.delete("/api/input-files")
async def delete_all_input_files():
    """Clears out every video in input/ at once, along with each one's
    thumbnail/transcript/plan - for starting a clean slate rather than
    deleting a long list one at a time."""
    deleted = []
    for path in sorted(INPUT_DIR.glob("*")):
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        _delete_input_file(path)
        deleted.append(path.name)
    return {"deleted": deleted}


def _list_filler_files() -> list[dict]:
    files = []
    for path in sorted(FILLER_DIR.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True):
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        try:
            thumb_name = _ensure_thumbnail(path, thumb_dir=FILLER_THUMB_DIR)
            thumbnail = f"/media/filler-thumbnails/{thumb_name}"
        except Exception as e:
            print(f"[server] Could not generate thumbnail for {path.name}: {e}")
            thumbnail = None
        files.append({
            "filename": path.name,
            "size_mb": round(path.stat().st_size / (1024 * 1024), 1),
            "thumbnail": thumbnail,
        })
    return files


@app.get("/api/filler-files")
async def filler_files():
    """Gameplay/background clips sitting in filler/ - your own footage, used
    as the bottom half of the split-screen clip layout (see cut_clips.py's
    make_split_screen_variant). Never auto-populated from the internet."""
    loop = asyncio.get_event_loop()
    files = await loop.run_in_executor(None, _list_filler_files)
    return {"files": files}


@app.post("/api/upload-filler")
async def upload_filler(file: UploadFile = File(...)):
    dest = FILLER_DIR / Path(file.filename).name  # strip any directory components
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    return {"path": str(dest)}


@app.delete("/api/filler-files/{filename}")
async def delete_filler_file(filename: str):
    path = FILLER_DIR / Path(filename).name  # strip any directory components
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found.")
    path.unlink()
    thumb_path = FILLER_THUMB_DIR / f"{path.stem}.jpg"
    if thumb_path.exists():
        thumb_path.unlink()
    return {"deleted": filename}


@app.get("/api/discover-filler")
async def discover_filler(q: str = "minecraft parkour gameplay no copyright"):
    """Search results for filler/background footage candidates - NOT
    rights-verified like the main Discover tab's curated channels. Showing up
    here isn't permission to use it; check the source channel's own license
    before downloading anything."""
    loop = asyncio.get_event_loop()
    try:
        videos = await loop.run_in_executor(None, lambda: discover_filler_candidates(q))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"videos": videos}


@app.get("/api/discover-input")
async def discover_input(q: str):
    """Plain keyword search for source videos to bring into input/ - same
    underlying YouTube search as the Filler tab's Discover (not the
    rights-verified curated Discover tab), just without a filler-specific
    default query. Showing up here isn't permission to use it; check the
    source's own license before using or downloading anything."""
    if not q.strip():
        raise HTTPException(status_code=400, detail="Enter something to search for.")
    loop = asyncio.get_event_loop()
    try:
        videos = await loop.run_in_executor(None, lambda: discover_filler_candidates(q))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"videos": videos}


@app.get("/api/input-file/{stem}/transcript")
async def get_input_transcript(stem: str):
    transcript_path = TRANSCRIPTS_DIR / f"{stem}.json"
    if not transcript_path.exists():
        raise HTTPException(status_code=404, detail="No transcript yet for this file.")
    segments = load_transcript(str(transcript_path))
    text = " ".join(s["text"].strip() for s in segments)
    return {"segments": segments, "text": text}


@app.get("/api/input-file/{stem}/prompt")
async def get_input_prompt(
    stem: str,
    max_clips: int = 8,
    min_duration: float = DEFAULT_MIN_DURATION,
    max_duration: float = DEFAULT_MAX_DURATION,
    mode: str = "auto",
):
    """The exact prompt this pipeline would send to Groq, built over the
    FULL transcript in one piece (no chunking) - meant for pasting into a
    more capable outside model that doesn't need our free-tier-driven
    per-request token limits, not for us to call automatically."""
    transcript_path = TRANSCRIPTS_DIR / f"{stem}.json"
    if not transcript_path.exists():
        raise HTTPException(status_code=400, detail="Transcribe this file first - the prompt needs the transcript.")
    segments = load_transcript(str(transcript_path))
    hint = build_performance_hint()
    if mode == "stream" or (mode != "talk" and (TRANSCRIPTS_DIR / f"{stem}.windows.json").exists()):       # mode: "stream" / "talk" (podcast) forces one; "auto" follows how the file was transcribed
        # A stream-mode transcript: only the loud windows, so it needs the
        # prompt that knows about that, not the talking-head one.
        source = {}
        try:
            with open((INPUT_DIR / stem).with_suffix(".source.json"), "r", encoding="utf-8") as f:
                source = json.load(f)
        except (OSError, json.JSONDecodeError):
            pass
        system = build_stream_system_prompt(min_duration, max_duration, hint, source.get("uploader"))
    else:
        system = build_system_prompt(min_duration, max_duration, hint)
    return {"system": system, "user": build_user_prompt(segments, max_clips)}


@app.post("/api/input-file/{stem}/plan")
async def post_input_plan(stem: str, payload: dict):
    """Turns a pasted JSON response (from an outside model, given the prompt
    above) into a real, validated clip plan - same timestamp-snapping and
    duration checks the automated selection path uses, so a plan from any
    source gets the same guarantees before it's cut/uploaded."""
    raw = payload.get("raw", "")
    if not raw or not raw.strip():
        raise HTTPException(status_code=400, detail="Paste the model's JSON response first.")

    transcript_path = TRANSCRIPTS_DIR / f"{stem}.json"
    if not transcript_path.exists():
        raise HTTPException(status_code=400, detail="Transcribe this file first - validating timestamps needs the transcript.")
    segments = load_transcript(str(transcript_path))

    try:
        clips = parse_clips_json(raw)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))

    validated = validate_clips(clips, segments)
    if not validated:
        raise HTTPException(
            status_code=400,
            detail="None of the pasted clips passed validation (bad/misaligned timestamps, "
                   "too short, or over the 180s Shorts limit).",
        )

    # validate_clips only keeps the fields the model returns, so without this a
    # pasted plan would lose its streamer/mode/loudness tags and show up as
    # "(untagged)" in Analytics.
    try:
        with open((INPUT_DIR / stem).with_suffix(".source.json"), "r", encoding="utf-8") as f:
            source_info = json.load(f)
    except (OSError, json.JSONDecodeError):
        source_info = {}
    mode = "stream" if (TRANSCRIPTS_DIR / f"{stem}.windows.json").exists() else "talk"
    streamer = (payload.get("streamer") or "").strip() or source_info.get("uploader")
    annotate_clips(validated, stem, streamer, mode, source_info)

    plan_path = save_plan(stem, validated, out_dir=str(CLIPS_DIR))
    return {"clips": validated, "plan_path": plan_path}


@app.get("/api/discover")
async def discover_videos(streamer: str = "all", refresh: bool = False):
    """Recent long streams and videos (40+ minutes): GTA 6 (searched) and the IShowSpeed / Kai Cenat channels."""
    loop = asyncio.get_event_loop()
    try:
        videos = await loop.run_in_executor(None, lambda: discover_streams(streamer, force=refresh))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Could not reach YouTube: {e}")
    return {"videos": videos, "streamers": ["GTA 6", *STREAMER_CHANNELS]}


@app.get("/api/clip-template")
async def clip_template_get():
    import clipper_template
    return clipper_template.load()


@app.post("/api/clip-template")
async def clip_template_set(payload: dict):
    """Turns the KadClipper clip template on/off and sets its handle and call to action (data/clip_template.json)."""
    import clipper_template
    return clipper_template.save(enabled=payload.get("enabled"), handle=payload.get("handle"), cta=payload.get("cta"), account=payload.get("account"), gta_tag=payload.get("gta_tag"), layout=payload.get("layout"))


@app.get("/api/token-budget")
async def token_budget_status():
    usage = all_usage_today(MODEL_FALLBACK_CHAIN)
    # Report in fallback-chain order so the UI shows the model actually in
    # use first, with the models it'll fall back to after it.
    models = [
        {"model": m, **usage[m]}
        for m in MODEL_FALLBACK_CHAIN
        if m in usage
    ]
    return {"models": models}


@app.get("/api/tracker")
async def tracker_view(refresh: bool = False):
    """Views, likes, comments per post on Instagram and Facebook, for every connected account."""
    import tracker
    return await asyncio.get_event_loop().run_in_executor(None, lambda: tracker.collect(force=refresh))


@app.get("/api/analytics-data")
async def analytics_data(refresh: bool = False):
    """Views of every episode on every platform (analytics_pull.py): YouTube, Instagram and Facebook read live, TikTok from the numbers typed in."""
    import analytics_pull
    def run():
        snap = analytics_pull.load(force=refresh)
        try:
            tiktok = json.loads((BASE_DIR / "data" / "tiktok_daily.json").read_text(encoding="utf-8"))     # tiktok_import.py: the account's views per day
        except (OSError, ValueError):
            tiktok = None
        return {"at": snap["at"], "unmatched": snap.get("unmatched", 0), "rows": analytics_pull.table(snap), "tiktok_daily": tiktok}
    return await asyncio.get_event_loop().run_in_executor(None, run)


@app.post("/api/analytics-manual")
async def analytics_manual(payload: dict):
    """A number typed into the Analytics table (TikTok views for one episode). Empty = remove."""
    import analytics_pull
    ep, plat, raw = str(payload.get("ep", "")), str(payload.get("platform", "tiktok")), payload.get("views")
    if not re.fullmatch(r"ep\d{2,3}", ep) or plat not in ("tiktok", "youtube", "instagram", "facebook"):
        raise HTTPException(status_code=400, detail="bad episode or platform")
    try:
        views = None if raw in (None, "") else int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="views must be a whole number")
    if views is not None and views < 0:
        raise HTTPException(status_code=400, detail="views must be 0 or more")
    analytics_pull.set_manual(plat, ep, views)
    return {"ok": True}


@app.get("/api/analytics")
async def analytics():
    """Local upload log (title, hook_mechanic, duration - things only we
    know, since YouTube has no concept of "hook_mechanic") enriched with
    real view/retention numbers from the YouTube Analytics API wherever
    that's available. Degrades to local-only numbers (counts, no
    views/retention) if the API isn't enabled yet or a video is too recent
    for YouTube to have processed stats for."""
    records = read_log()
    video_ids = [r["video_id"] for r in records if r.get("video_id")]

    loop = asyncio.get_event_loop()
    stats: dict = {}
    live_data_available = False
    if video_ids:
        try:
            stats = await loop.run_in_executor(None, fetch_video_stats, video_ids)
            live_data_available = True
        except Exception as e:
            print(f"[server] Live YouTube stats unavailable, showing local data only: {e}")

    # The real channel-wide count, straight from YouTube - not len(records),
    # which only knows about clips uploaded through this pipeline since local
    # logging was added, not the channel's actual full history.
    channel_video_count = None
    try:
        channel_stats = await loop.run_in_executor(None, get_channel_stats)
        channel_video_count = channel_stats["video_count"]
    except Exception as e:
        print(f"[server] Could not fetch real channel video count: {e}")

    mechanic_buckets: dict = {}
    for r in records:
        hm = r.get("hook_mechanic", "unknown")
        bucket = mechanic_buckets.setdefault(
            hm, {"count": 0, "views_sum": 0, "pct_sum": 0.0, "with_stats": 0}
        )
        bucket["count"] += 1
        s = stats.get(r.get("video_id"))
        if s:
            bucket["views_sum"] += s["views"]
            bucket["pct_sum"] += s["avg_view_percentage"]
            bucket["with_stats"] += 1

    hook_mechanics = []
    for hm, b in mechanic_buckets.items():
        entry = {"hook_mechanic": hm, "count": b["count"]}
        if b["with_stats"]:
            entry["avg_views"] = round(b["views_sum"] / b["with_stats"], 1)
            entry["avg_view_percentage"] = round(b["pct_sum"] / b["with_stats"], 1)
        hook_mechanics.append(entry)

    recent = sorted(records, key=lambda r: r.get("uploaded_at", ""), reverse=True)[:15]
    for r in recent:
        s = stats.get(r.get("video_id"))
        if s:
            r["views"] = s["views"]
            r["avg_view_percentage"] = s["avg_view_percentage"]

    # A verdict, not just a chart - which mechanic actually wins, and by how
    # much, plus the concrete best/worst clip to go study. Needs >=2 records
    # with real stats to say anything meaningful; otherwise these stay null
    # and the UI explains why rather than showing an empty comparison.
    records_with_stats = [
        {**r, **stats[r["video_id"]]}
        for r in records
        if r.get("video_id") in stats
    ]

    mechanic_insight = None
    ranked_mechanics = sorted(
        (h for h in hook_mechanics if h.get("avg_view_percentage") is not None),
        key=lambda h: h["avg_view_percentage"],
        reverse=True,
    )
    if len(ranked_mechanics) >= 2 and ranked_mechanics[0]["hook_mechanic"] != ranked_mechanics[-1]["hook_mechanic"]:
        best, worst = ranked_mechanics[0], ranked_mechanics[-1]
        mechanic_insight = {
            "best_mechanic": best["hook_mechanic"],
            "best_pct": best["avg_view_percentage"],
            "worst_mechanic": worst["hook_mechanic"],
            "worst_pct": worst["avg_view_percentage"],
            "gap": round(best["avg_view_percentage"] - worst["avg_view_percentage"], 1),
        }

    best_clip = worst_clip = None
    if records_with_stats:
        best_clip = max(records_with_stats, key=lambda r: r["avg_view_percentage"])
        worst_clip = min(records_with_stats, key=lambda r: r["avg_view_percentage"])
        if best_clip["video_id"] == worst_clip["video_id"]:
            worst_clip = None  # only one data point - nothing to contrast

    duration_insight = None
    if len(records_with_stats) >= 4:
        by_duration = sorted(records_with_stats, key=lambda r: r["duration_sec"])
        mid = len(by_duration) // 2
        shorter, longer = by_duration[:mid], by_duration[mid:]
        duration_insight = {
            "shorter_avg_duration": round(sum(r["duration_sec"] for r in shorter) / len(shorter), 1),
            "shorter_avg_pct": round(sum(r["avg_view_percentage"] for r in shorter) / len(shorter), 1),
            "longer_avg_duration": round(sum(r["duration_sec"] for r in longer) / len(longer), 1),
            "longer_avg_pct": round(sum(r["avg_view_percentage"] for r in longer) / len(longer), 1),
        }

    # Cheap, data-driven stand-in for real A/B title testing: YouTube's actual
    # title/thumbnail experiments (Test & compare) aren't available at this
    # channel's size/eligibility tier yet, but we can still correlate title
    # *patterns* already in the wild against real retention - e.g. whether a
    # concrete number in the title (matching the stakes_or_numbers mechanic's
    # own "specific beats vague" logic) actually holds viewers better here.
    title_insight = None
    if len(records_with_stats) >= 4:
        with_number = [r for r in records_with_stats if re.search(r"\d", r.get("title", ""))]
        without_number = [r for r in records_with_stats if not re.search(r"\d", r.get("title", ""))]
        if with_number and without_number:
            title_insight = {
                "with_number_avg_pct": round(sum(r["avg_view_percentage"] for r in with_number) / len(with_number), 1),
                "with_number_count": len(with_number),
                "without_number_avg_pct": round(sum(r["avg_view_percentage"] for r in without_number) / len(without_number), 1),
                "without_number_count": len(without_number),
            }

    # The actual verdict for the split-screen experiment: real retention for
    # the split-screen variant vs the normal layout, so switching the whole
    # channel over (or not) is a decision backed by this channel's own data
    # instead of a guess. Older records predate the "format" field, so they
    # default to "normal" rather than silently vanishing from the comparison.
    format_insight = None
    split_screen = [r for r in records_with_stats if r.get("format") == "split_screen"]
    normal = [r for r in records_with_stats if r.get("format", "normal") == "normal"]
    if split_screen and normal:
        format_insight = {
            "split_screen_avg_pct": round(sum(r["avg_view_percentage"] for r in split_screen) / len(split_screen), 1),
            "split_screen_count": len(split_screen),
            "normal_avg_pct": round(sum(r["avg_view_percentage"] for r in normal) / len(normal), 1),
            "normal_count": len(normal),
        }

    return {
        "total_uploads": channel_video_count if channel_video_count is not None else len(records),
        "tracked_uploads": len(records),
        "channel_count_available": channel_video_count is not None,
        "live_data_available": live_data_available,
        "records_with_stats": len(records_with_stats),
        "mechanic_insight": mechanic_insight,
        "best_clip": best_clip,
        "worst_clip": worst_clip,
        "duration_insight": duration_insight,
        "title_insight": title_insight,
        "format_insight": format_insight,
        "breakdowns": compute_breakdowns(records_with_stats),
        "hook_mechanics": hook_mechanics,
        "recent": recent,
    }


@app.post("/api/copy-to-clipboard")
async def copy_to_clipboard(payload: dict, request: Request):
    """Last-resort for the dashboard's Copy buttons when the browser refuses
    clipboard access (Safari does this often). The server runs on your own
    machine, so it can put the text on the system clipboard itself - but only
    for requests coming from that same machine, never from the network."""
    if request.client is None or request.client.host not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="Only available when the dashboard is opened on this machine.")
    if not shutil.which("pbcopy"):
        raise HTTPException(status_code=501, detail="Server-side copy is only supported on macOS.")
    text = payload.get("text")
    if not isinstance(text, str):
        raise HTTPException(status_code=400, detail="text is required")
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True)
    return {"copied": len(text)}


# ---------------- Series (AI story videos) ----------------

@app.get("/api/series")
async def get_series():
    loop = asyncio.get_event_loop()
    return {"series": await loop.run_in_executor(None, series_mod.list_series), "pitches": series_mod.PITCHES}


@app.get("/api/series/{slug}/episode/{number}/prompt")
async def series_episode_prompt(slug: str, number: int):
    try:
        return series_mod.episode_prompt(slug, number)
    except (OSError, IndexError, KeyError):
        raise HTTPException(status_code=404, detail="That series or episode isn't in the plan.")


@app.post("/api/series/{slug}/episode/{number}/script")
async def series_save_script(slug: str, number: int, payload: dict):
    """A script written by someone else (an outside model, or you) - checked the same way as one the app writes."""
    raw = (payload.get("raw") or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Paste the episode JSON first.")
    raw = re.sub(r"^```(?:json)?|```$", "", raw).strip()
    try:
        ep = json.loads(raw)
        series_mod.save_episode(slug, number, ep)
    except (json.JSONDecodeError, RuntimeError, KeyError, TypeError, OSError, IndexError, ValueError, AttributeError) as e:
        raise HTTPException(status_code=400, detail=f"Could not use that script: {e}")
    return series_mod.episode_status(series_mod.episode_dir(slug, number))


@app.post("/api/series/post")
async def series_post(payload: dict):
    """Posts a finished episode video to the chosen platforms. Only ever runs from an explicit button press."""
    slug, number = payload.get("slug"), int(payload.get("number", 1))
    platforms = payload.get("platforms") or []
    ep_dir = series_mod.episode_dir(slug, number)
    status = series_mod.episode_status(ep_dir)
    if not status.get("video"):
        raise HTTPException(status_code=400, detail="Render this episode's video first.")
    if not platforms:
        raise HTTPException(status_code=400, detail="Pick at least one platform.")
    story = json.loads((ep_dir / "story.json").read_text(encoding="utf-8"))
    title = story["title"][:100]
    description = f"{story.get('summary', '')}\n"
    credit = story.get("credit")
    if credit:                                      # SCP adaptations: credit the source in the description too (CC BY-SA 3.0)
        credit_txt = (ep_dir / "credit.txt")
        description += "\n" + (credit_txt.read_text(encoding="utf-8") if credit_txt.exists() else credit["line"])
    cat = _story_caption_info(slug, story)["category"]
    loop = asyncio.get_event_loop()
    from social_post import post_video
    try:
        acct = accounts.clean_name(payload.get("account")) if payload.get("account") else accounts.for_series(slug)      # the series decides, unless a button says otherwise
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    out = await loop.run_in_executor(None, lambda: post_video(
        str(series_mod.STORIES_DIR / status["video"]), title, description, platforms,
        payload.get("privacy", "public"), aigc=True, captions=payload.get("captions") or None, category=cat,
        youtube_license="creativeCommon" if credit else "youtube", account=acct))
    out["cleaned"] = []
    if payload.get("cleanup") and out.get("all_ok"):         # only when EVERY ticked platform took it
        out["cleaned"] = await loop.run_in_executor(None, lambda: series_mod.archive_posted(ep_dir, out["results"]))
    return out


def _story_caption_info(slug: str, story: dict) -> dict:
    import captions
    sj = series_mod.STORIES_DIR / slug / "series.json"
    genre = json.loads(sj.read_text(encoding="utf-8")).get("genre", "") if sj.exists() else ""
    first = story["scenes"][0]["lines"][0]["text"] if story.get("scenes") and story["scenes"][0].get("lines") else ""
    return {"title": story["title"], "summary": story.get("summary", ""), "hook": first,
            "category": captions.category_for(genre, story.get("format", ""), slug, story["title"])}


# ---------------------------------------------------------------- Daily job tab: pause, queue, hold
@app.get("/api/daily")
async def daily_overview():
    import auto_daily
    return await asyncio.to_thread(auto_daily.panel)


@app.post("/api/daily/tiktok-resend")
async def daily_tiktok_resend(payload: dict):
    import auto_daily
    try:
        note = await asyncio.to_thread(auto_daily.resend_tiktok_draft, int(payload["episode"]))
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e)[:300])
    return {"note": note}


@app.post("/api/daily/mark-posted")
async def daily_mark_posted(payload: dict):
    import auto_daily
    auto_daily.mark_posted(int(payload["episode"]), list(payload.get("platforms") or auto_daily.PLATFORMS))
    return await asyncio.to_thread(auto_daily.panel)


@app.post("/api/daily/pause")
async def daily_pause(payload: dict):
    import auto_daily
    auto_daily.set_paused(bool(payload.get("paused")))
    return auto_daily.panel()


@app.post("/api/daily/queue")
async def daily_queue(payload: dict):
    import auto_daily
    nums = [re.sub(r"\D", "", str(x)) for x in payload.get("queue", [])]
    auto_daily.save_queue(list(dict.fromkeys(n.zfill(3) for n in nums if n)))
    return auto_daily.panel()


@app.post("/api/daily/hold")
async def daily_hold(payload: dict):
    import auto_daily
    until = payload.get("until") or None
    if until and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(until)):
        raise HTTPException(status_code=400, detail="Date must look like 2026-10-31.")
    auto_daily.set_hold(int(payload["episode"]), until)
    return auto_daily.panel()


# ---------------------------------------------------------------- Accounts tab: connect YouTube / Facebook / Instagram / TikTok
_tiktok_login: dict[str, str | None] = {}


def _account_id(account: str | None) -> str:
    try:
        return accounts.clean_name(account)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/accounts")
async def accounts_overview(account: str = ""):
    """Setup guides + live status for every platform, for ONE account (the main one unless ?account=name). Secrets are never sent: only whether a key is set."""
    import setup_guides as sg
    import google_auth
    acct = _account_id(account)
    status = {p["name"]: p for p in platform_status(acct)}
    out = []
    for pid, g in sg.GUIDES.items():
        covers = g.get("covers", [pid])
        out.append({"id": pid, "label": g["label"], "level": g["level"], "time": g["time"], "needs": g["needs"], "steps": g["steps"],
                    "notes": g.get("account_notes", []) if acct != accounts.DEFAULT else [],
                    "keys": sg.key_state(pid, acct), "login": g["login"], "covers": covers,
                    "client_secret_file": bool(g.get("client_secret_file")), "client_secret_present": Path(google_auth.CLIENT_SECRET_FILE).exists() if g.get("client_secret_file") else None,
                    "status": [{"name": c, "label": status[c]["label"], "configured": status[c]["configured"], "missing": status[c]["missing"]} for c in covers if c in status]})
    return {"platforms": out, "account": acct, "accounts": accounts.list_accounts()}


@app.post("/api/accounts/create")
async def accounts_create(payload: dict):
    """A new set of channels (for example a second series on its own YouTube / Facebook / Instagram / TikTok)."""
    try:
        return accounts.create(payload.get("id") or "", payload.get("label") or "")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/accounts/{platform}/keys")
async def accounts_save_keys(platform: str, payload: dict, account: str = ""):
    import setup_guides as sg
    if platform not in sg.GUIDES:
        raise HTTPException(status_code=404, detail="Unknown platform")
    saved = sg.save_keys(platform, payload.get("values") or {}, _account_id(account))
    return {"saved": saved}


@app.post("/api/accounts/youtube/client-secret")
async def accounts_youtube_client_secret(payload: dict):
    import setup_guides as sg
    try:
        path = sg.save_client_secret(payload.get("json", ""))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"saved": path.name}


@app.post("/api/accounts/youtube/login")
async def accounts_youtube_login(account: str = ""):
    """Opens Google's consent page in the browser on THIS computer and waits until you approve it. For another account the login is saved
    in its own token file - sign in with the Google account that owns THAT channel."""
    import google_auth
    acct = _account_id(account)

    def login():
        with accounts.use(acct):
            return google_auth.get_credentials()
    loop = asyncio.get_event_loop()
    try:
        await loop.run_in_executor(None, login)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"YouTube login failed: {e}")
    return {"ok": True}


@app.post("/api/accounts/meta/login")
async def accounts_meta_login(payload: dict, account: str = ""):
    import social_auth
    from social_common import SocialError, env
    acct = _account_id(account)
    with accounts.use(acct):
        app_id, app_secret = env("META_APP_ID"), env("META_APP_SECRET")          # the app keys are shared unless this account has its own
    if not (app_id and app_secret):
        raise HTTPException(status_code=400, detail="Save the App ID and App Secret first.")
    token = (payload.get("user_token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Paste the User token from the Graph API Explorer.")

    def login():
        with accounts.use(acct):
            return social_auth.login_meta(token, app_id, app_secret, (payload.get("page_id") or "").strip() or None)
    loop = asyncio.get_event_loop()
    try:
        r = await loop.run_in_executor(None, login)
    except SocialError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return r


@app.post("/api/accounts/tiktok/link")
async def accounts_tiktok_link(account: str = ""):
    import secrets as _secrets
    import social_auth
    from social_common import env
    acct = _account_id(account)
    with accounts.use(acct):
        key, secret, redirect = env("TIKTOK_CLIENT_KEY"), env("TIKTOK_CLIENT_SECRET"), env("TIKTOK_REDIRECT_URI")
    if not (key and secret and redirect):
        raise HTTPException(status_code=400, detail="Save the Client key, Client secret and Redirect URI first.")
    _tiktok_login[acct] = _secrets.token_urlsafe(16)                   # one pending login per account
    return {"url": social_auth.tiktok_authorize_url(key, redirect, _tiktok_login[acct])}


@app.post("/api/accounts/tiktok/finish")
async def accounts_tiktok_finish(payload: dict, account: str = ""):
    import social_auth
    from social_common import SocialError, env
    acct = _account_id(account)
    if not _tiktok_login.get(acct):
        raise HTTPException(status_code=400, detail="Press 'Get login link' first.")

    def finish():
        with accounts.use(acct):                                        # the token is saved under this account's own name
            return social_auth.login_tiktok(env("TIKTOK_REDIRECT_URI"), payload.get("pasted", ""), _tiktok_login[acct])
    loop = asyncio.get_event_loop()
    try:
        r = await loop.run_in_executor(None, finish)
    except SocialError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _tiktok_login[acct] = None
    return r


@app.post("/api/series/{slug}/episode/{number}/export")
async def series_export_episode(slug: str, number: int):
    """MANUAL MODE: the video + every platform's caption saved in exports/<series>-epNN/, for posting by hand. Needs no accounts."""
    import export_posts
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(None, lambda: export_posts.export_episode(slug, number))
    except (RuntimeError, FileNotFoundError, KeyError) as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/caption")
async def write_caption(payload: dict):
    """Writes the per-platform captions + tags for the post dialog (editable there before anything is posted)."""
    import captions
    ep_dir = series_mod.episode_dir(payload.get("slug"), int(payload.get("number", 1)))
    if not (ep_dir / "story.json").exists():
        raise HTTPException(status_code=404, detail="Episode not found")
    info = _story_caption_info(payload["slug"], json.loads((ep_dir / "story.json").read_text(encoding="utf-8")))
    if (ep_dir / "captions.json").exists():          # hand-written captions for this episode win (e.g. Arabic ones)
        caps = json.loads((ep_dir / "captions.json").read_text(encoding="utf-8"))
        return {"captions": caps, "category": info["category"], "credit": None}
    loop = asyncio.get_event_loop()
    caps = await loop.run_in_executor(None, lambda: captions.write_captions(info, remember=False))
    story = json.loads((ep_dir / "story.json").read_text(encoding="utf-8"))
    if story.get("credit"):                         # the licence requires it on every copy: it is added here so you can see it, and edit around it
        line = story["credit"]["line"]
        for k in ("instagram", "facebook", "tiktok", "youtube"):
            caps[k] = (caps.get(k, "") + "\n\n" + line).strip()
    return {"captions": caps, "category": info["category"], "credit": story.get("credit")}


@app.post("/api/series/{slug}/episodes")
async def series_add_episode(slug: str, payload: dict):
    """Adds an episode to an existing series: SCP numbers for a Foundation Tapes series, an idea (or nothing) for a story series."""
    if not (series_mod.STORIES_DIR / slug / "series.json").exists():
        raise HTTPException(status_code=404, detail="Series not found")
    loop = asyncio.get_event_loop()
    try:
        added = await loop.run_in_executor(None, lambda: series_mod.add_episode(slug, str(payload.get("hint", ""))))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"added": [e["title"] for e in added]}


@app.post("/api/series/{slug}/episode/{number}/clear")
async def series_clear_episode(slug: str, number: int):
    ep_dir = series_mod.episode_dir(slug, number)
    if not (ep_dir / "story.json").exists():
        raise HTTPException(status_code=404, detail="Episode not found")
    try:
        return {"deleted": series_mod.clear_episode_files(ep_dir)}
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/series/{slug}")
async def series_delete(slug: str):
    try:
        series_mod.delete_series(slug)
    except RuntimeError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True}


@app.get("/api/series/{slug}/episode/{number}/shots")
async def shots_get(slug: str, number: int):
    ep_dir = series_mod.episode_dir(slug, number)
    if not (ep_dir / "story.json").exists():
        raise HTTPException(status_code=404, detail="Episode not found")
    return {"shots": shots_mod.shot_list(str(ep_dir))}


@app.post("/api/series/{slug}/episode/{number}/shots/plan")
async def shots_plan(slug: str, number: int):
    ep_dir = series_mod.episode_dir(slug, number)
    if not (ep_dir / "story.json").exists():
        raise HTTPException(status_code=404, detail="Episode not found")
    loop = asyncio.get_event_loop()
    try:
        return {"shots": await loop.run_in_executor(None, lambda: shots_mod.plan_shots(str(ep_dir)))}
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/series/{slug}/episode/{number}/shots/{scene}/prompt")
async def shots_prompt(slug: str, number: int, scene: int, payload: dict):
    ep_dir = series_mod.episode_dir(slug, number)
    if not (ep_dir / "story.json").exists():
        raise HTTPException(status_code=404, detail="Episode not found")
    shots_mod.set_prompt(str(ep_dir), scene, str(payload.get("prompt", "")))
    return {"ok": True}


@app.post("/api/series/{slug}/episode/{number}/motion/{scene}")
async def motion_import(slug: str, number: int, scene: int, file: UploadFile = File(...)):
    ep_dir = series_mod.episode_dir(slug, number)
    if not (ep_dir / "story.json").exists():
        raise HTTPException(status_code=404, detail="Episode not found")
    data = await file.read()
    if len(data) < 1000 or not (file.filename or "").lower().endswith((".mp4", ".mov", ".webm", ".mkv")):
        raise HTTPException(status_code=400, detail="Upload the video file you downloaded (.mp4).")
    shots_mod.import_clip(str(ep_dir), scene, data)
    return series_mod.episode_status(ep_dir)


@app.post("/api/stop-run")
async def stop_run():
    """Requests that the in-progress run stop at its next safe checkpoint
    (between Groq chunks/cooldowns, between clip cuts, between spaced-out
    uploads, or between whisper segments) - a live worker thread can't be
    killed outright, so this is cooperative rather than instant."""
    if not run_state.active:
        raise HTTPException(status_code=400, detail="No run is currently active.")
    run_state.cancel_event.set()
    return {"stopping": True}


@app.get("/api/run-status")
async def run_status():
    """Lets a fresh page load (a reload, or a second tab) find out a run is
    already in progress - and catch up on everything it's logged so far -
    instead of just showing idle because no WebSocket message ever told
    this particular page load about it."""
    return {"active": run_state.active, "log": run_state.log}


@app.get("/api/existing-clips")
async def existing_clips(stem: str | None = None):
    """Clips already sitting in output/ from past runs (e.g. after a server
    restart, or clips generated via the CLI) that haven't been uploaded yet -
    uploaded ones are deleted locally once they're live on YouTube. Pass
    ?stem=<input filename stem> to scope this to one input file's clips
    (they're named f"{stem}_clipNN" by cut_clips.py)."""
    clips = []
    for meta_path in sorted(OUTPUT_DIR.glob("*.json")):
        if stem and not meta_path.stem.startswith(f"{stem}_clip"):
            continue
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        video_path = Path(meta.get("video_path", ""))
        if not video_path.exists():
            continue
        clips.append({
            **meta,
            "meta_path": str(meta_path),
            "url": f"/media/output/{video_path.name}",
        })
    return {"clips": clips}


@app.post("/api/clips/split-screen")
async def create_split_screen_variant(payload: dict):
    """Re-cuts an already-produced clip with a split-screen layout (the real
    content + captions on top, looping gameplay footage on the bottom)
    instead of the normal blurred-backdrop one - a separate clip sitting
    alongside the original, meant to be uploaded and compared against it via
    the Analytics tab rather than committing the whole channel to the new
    look on a guess. Needs at least one clip in filler/ to draw from, unless
    filler_filename picks one explicitly."""
    meta_path = payload.get("meta_path")
    if not meta_path:
        raise HTTPException(status_code=400, detail="meta_path is required")

    filler_filename = payload.get("filler_filename")
    # Strip any directory components - this is a user-facing filename, not a
    # trusted path, and filler/ is the only place it should ever resolve to.
    filler_path = str(FILLER_DIR / Path(filler_filename).name) if filler_filename else None

    loop = asyncio.get_event_loop()
    try:
        new_meta = await loop.run_in_executor(
            None,
            lambda: make_split_screen_variant(
                meta_path,
                input_dir=str(INPUT_DIR),
                transcripts_dir=str(TRANSCRIPTS_DIR),
                out_dir=str(OUTPUT_DIR),
                filler_path=filler_path,
            ),
        )
    except FileNotFoundError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))

    video_path = Path(new_meta["video_path"])
    new_meta_path = Path(meta_path).parent / f"{Path(meta_path).stem}_split.json"
    # The split-screen version REPLACES the original, so you never end up posting two versions of the same moment.
    # Only after the new one exists on disk, and never for a clip that has already been posted somewhere.
    deleted_original = False
    try:
        old = json.loads(Path(meta_path).read_text(encoding="utf-8"))
        posted_somewhere = bool(old.get("posted") or old.get("youtube_video_id"))
        if video_path.exists() and new_meta_path.exists() and not posted_somewhere and Path(meta_path) != new_meta_path:
            from upload_youtube import delete_uploaded_clip
            delete_uploaded_clip(meta_path, old["video_path"])
            deleted_original = True
    except (OSError, json.JSONDecodeError, KeyError):
        pass
    return {
        "deleted_original": deleted_original,
        **new_meta,
        "meta_path": str(new_meta_path),
        "url": f"/media/output/{video_path.name}",
    }


@app.delete("/api/clips")
async def clear_all_clips():
    """Actually deletes every not-yet-uploaded clip sitting in output/ - the
    .mp4, its .json metadata, and its .srt captions if present. (Uploaded
    clips already have no local files by this point - upload_youtube.py
    deletes them right after a successful upload - so this only ever
    destroys clips you decided not to post.) The source video and clip plan
    aren't touched, so a cleared clip can still be re-cut later if wanted."""
    deleted = 0
    for meta_path in sorted(OUTPUT_DIR.glob("*.json")):
        try:
            with open(meta_path, "r", encoding="utf-8") as f:
                meta = json.load(f)
        except (json.JSONDecodeError, OSError):
            meta = {}

        video_path_str = meta.get("video_path", "")
        if video_path_str:
            video_path = Path(video_path_str)
            if video_path.exists():
                video_path.unlink()

        srt_path = meta_path.with_suffix(".srt")
        if srt_path.exists():
            srt_path.unlink()

        meta_path.unlink()
        deleted += 1

    return {"deleted": deleted}


@app.post("/api/upload-video")
async def upload_video(file: UploadFile = File(...)):
    dest = INPUT_DIR / file.filename
    with dest.open("wb") as f:
        shutil.copyfileobj(file.file, f)
    return {"path": str(dest)}


@app.post("/api/upload-short")
async def upload_short(file: UploadFile | None = File(None), url: str = Form(""), title: str = Form(""), captions: str = Form("1"), gta_tag: str = Form(""), layout: str = Form("")):
    """An already-finished vertical short -> the KadClipper template (clip_from_short.py) -> a normal clip card, ready to review and post."""
    folder = INPUT_DIR / "shorts"
    folder.mkdir(parents=True, exist_ok=True)
    loop = asyncio.get_event_loop()
    if url.strip():                                              # a link instead of a file: download it first (yt-dlp, any site it supports)
        try:
            dest = Path(await loop.run_in_executor(None, lambda: download_video(url.strip(), str(folder))))
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not download that link: {str(e)[:200]}")
    elif file is not None:
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(file.filename or "short.mp4").name) or "short.mp4"
        dest = folder / name
        with dest.open("wb") as f:
            shutil.copyfileobj(file.file, f)
    else:
        raise HTTPException(status_code=400, detail="Choose a file or paste a link.")
    import clip_from_short
    try:
        return await loop.run_in_executor(None, lambda: clip_from_short.make(dest, title, captions=captions != "0", gta_tag=None if gta_tag == "" else gta_tag != "0", layout=layout or None))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/social/status")
async def social_status(account: str = ""):
    """Which platforms have everything they need for an account (keys in its env file, a completed login)."""
    acct = _account_id(account)
    label = next((a["label"] for a in accounts.list_accounts() if a["id"] == acct), acct)
    return {"platforms": platform_status(acct), "account": acct, "account_label": label}


@app.post("/api/social/test/{platform}")
async def social_test(platform: str, account: str = ""):
    """A cheap authenticated call (who am I connected as) - posts nothing."""
    module = SOCIAL_MODULES.get(platform)
    if module is None:
        raise HTTPException(status_code=404, detail="Unknown platform")
    acct = _account_id(account)

    def check():
        with accounts.use(acct):
            gone = module.missing()
            if gone:
                return {"ok": False, "error": f"Missing: {', '.join(gone)}"}
            return {"ok": True, "message": module.check_connection()}
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(None, check)
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/upload-clip")
async def upload_clip(payload: dict):
    meta_path = payload.get("meta_path")
    privacy = payload.get("privacy", "public")
    platforms = payload.get("platforms")
    if not meta_path:
        raise HTTPException(status_code=400, detail="meta_path is required")
    import clipper_template
    try:                                                         # clips made with the KadClipper template post to ITS accounts, never the main channel
        try:
            tpl_acct = json.loads(Path(meta_path).read_text(encoding="utf-8")).get("template_account")
        except (OSError, ValueError):
            tpl_acct = None
        acct = accounts.clean_name(payload.get("account") or (clipper_template.active() or {}).get("account") or tpl_acct)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    def run(fn, *a):
        with accounts.use(acct):                                 # the account is a context variable: it has to be set inside the worker thread
            return fn(*a)

    loop = asyncio.get_event_loop()
    if platforms and platforms != ["youtube"]:
        # Several platforms: per-platform results, never a hard failure - the
        # ones that worked stay worked, and a retry only redoes the rest.
        return await loop.run_in_executor(None, run, post_clip, meta_path, platforms, privacy)
    try:
        result = await loop.run_in_executor(None, run, upload_from_meta_file, meta_path, privacy)
    except YouTubeUploadLimitExceeded as e:
        raise HTTPException(status_code=429, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    return result


async def _pump_subscriber(ws: WebSocket, queue: asyncio.Queue):
    """Forward messages from this connection's queue to the browser until
    the run finishes, then unsubscribe - shared by both the connection that
    started the run and any that joined later via 'watch'."""
    try:
        while True:
            msg = await queue.get()
            await ws.send_json(msg)
            if msg["type"] in ("done", "error", "stopped"):
                break
    except WebSocketDisconnect:
        pass
    finally:
        if queue in run_state.subscribers:
            run_state.subscribers.remove(queue)
        await ws.close()


@app.websocket("/ws/run")
async def ws_run(ws: WebSocket):
    await ws.accept()
    config = await ws.receive_json()
    my_queue: asyncio.Queue = asyncio.Queue()

    if config.get("watch"):
        # A page load (reload, or a second tab) that found an active run via
        # /api/run-status and wants to keep watching it, not start a new one.
        if not run_state.active:
            await ws.send_json({"type": "idle"})
            await ws.close()
            return
        run_state.subscribers.append(my_queue)
        await _pump_subscriber(ws, my_queue)
        return

    if not run_lock.acquire(blocking=False):
        await ws.send_json({"type": "error", "message": "A pipeline run is already in progress."})
        await ws.close()
        return

    loop = asyncio.get_event_loop()
    run_state.start()
    run_state.subscribers.append(my_queue)

    def on_clip(meta: dict):
        clip = dict(meta)
        clip["meta_path"] = str(Path(meta["video_path"]).with_suffix(".json"))
        clip["url"] = f"/media/output/{Path(meta['video_path']).name}"
        loop.call_soon_threadsafe(run_state.push, {"type": "clip", "clip": clip})

    def worker():
        old_stdout = sys.stdout
        sys.stdout = LineStreamer(loop, run_state)
        action = config.get("action", "full_run")
        cancel_event = run_state.cancel_event
        try:
            if action == "transcribe":
                # Just the transcription step, on demand - independent of
                # running the full pipeline, so it doesn't cost Groq budget
                # or redo work you don't need yet.
                video_path = config["video_path"]
                segments = run_transcribe(video_path, config.get("whisper_model", "small"), cancel_event=cancel_event)
                transcript_path = save_transcript(video_path, segments)
                loop.call_soon_threadsafe(
                    run_state.push,
                    {"type": "done", "count": 0, "transcript_path": transcript_path},
                )
            elif action == "download":
                # Just fetches a YouTube URL into input/ (or filler/, for
                # background gameplay footage) - no transcription/selection/
                # cutting - so it can be queued up ahead of time and run
                # later from the Input tab.
                target_dir = FILLER_DIR if config.get("target") == "filler" else INPUT_DIR

                def on_progress(percent):
                    loop.call_soon_threadsafe(run_state.push, {"type": "download_progress", "percent": percent})

                video_path = download_video(
                    config["url"], out_dir=str(target_dir), cancel_event=cancel_event, on_progress=on_progress,
                )
                loop.call_soon_threadsafe(
                    run_state.push,
                    {"type": "done", "count": 0, "video_path": video_path},
                )
            elif action == "series_auto":
                series_mod.make_episode(config["slug"], int(config["number"]) if config.get("number") else None, log=print, cancel_event=cancel_event)
                loop.call_soon_threadsafe(run_state.push, {"type": "done", "count": 0})
            elif action in ("series_create", "series_episode", "story_images", "story_preview", "story_render"):
                # AI story videos: write the series/episode, make pictures (slow, ~4-5 min each), preview, render.
                from story_images import generate_images
                from story_video import build_story, make_placeholders
                if action == "series_create":
                    if config.get("kind") == "scp":
                        new_slug = series_mod.create_scp_series(config.get("title", ""), config.get("scp_numbers", ""))
                    else:
                        new_slug = series_mod.create_series(config["title"], config["premise"], config.get("genre", ""), int(config.get("episodes", 6)))
                    if config.get("then_episode"):          # "make episode 1 right away"
                        series_mod.make_episode(new_slug, 1, log=print, cancel_event=cancel_event)
                else:
                    ep_dir = series_mod.episode_dir(config["slug"], int(config.get("number", 1)))
                    if action == "series_episode":
                        series_mod.write_episode(config["slug"], int(config["number"]))
                    elif action == "story_images":
                        generate_images(str(ep_dir), force=bool(config.get("force")), only=config.get("only"), cancel_event=cancel_event)
                    elif action == "story_preview":
                        build_story(str(ep_dir), images_dir=str(make_placeholders(str(ep_dir))), out_name="preview.mp4",
                                    motion="pan", cancel_event=cancel_event)
                    else:
                        series_mod.render_episode(config["slug"], int(config.get("number", 1)), motion=config.get("motion"), cancel_event=cancel_event)
                loop.call_soon_threadsafe(run_state.push, {"type": "done", "count": 0})
            elif action == "cut_plan":
                # Cuts clips straight from an existing plan.json (whether it
                # came from our own selection or a pasted external-model
                # result) - skips transcription and selection entirely.
                produced = process_all_clips(
                    config["video_path"],
                    config["plan_path"],
                    transcript_path=config.get("transcript_path"),
                    out_dir=str(OUTPUT_DIR),
                    burn_captions=bool(config.get("burn_captions", True)),
                    add_voiceover=bool(config.get("add_voiceover", False)),
                    on_clip=on_clip,
                    cancel_event=cancel_event,
                )
                loop.call_soon_threadsafe(run_state.push, {"type": "done", "count": len(produced)})
            elif action == "daily_queue":
                # Processes every video in input/ toward a daily clip target
                # in one run, then optionally uploads everything produced,
                # spaced out over the day - see queue_daily.py.
                produced = run_daily_queue(
                    target=int(config.get("target", 20)),
                    whisper_model=config.get("whisper_model", "small"),
                    do_upload=bool(config.get("upload", False)),
                    privacy=config.get("privacy", "public"),
                    platforms=config.get("platforms"),
                    spacing_minutes=float(config.get("spacing_minutes", 20.0)),
                    min_duration=float(config.get("min_duration", DEFAULT_MIN_DURATION)),
                    max_duration=float(config.get("max_duration", DEFAULT_MAX_DURATION)),
                    burn_captions=bool(config.get("burn_captions", True)),
                    add_voiceover=bool(config.get("add_voiceover", False)),
                    mode=config.get("mode", "talk"),
                    streamer=config.get("streamer"),
                    on_clip=on_clip,
                    cancel_event=cancel_event,
                )
                loop.call_soon_threadsafe(run_state.push, {"type": "done", "count": len(produced)})
            else:
                produced = run_pipeline(
                    config["video_path"],
                    max_clips=int(config.get("max_clips", 8)),
                    whisper_model=config.get("whisper_model", "small"),
                    do_upload=False,
                    burn_captions=bool(config.get("burn_captions", True)),
                    add_voiceover=bool(config.get("add_voiceover", False)),
                    min_duration=float(config.get("min_duration", DEFAULT_MIN_DURATION)),
                    max_duration=float(config.get("max_duration", DEFAULT_MAX_DURATION)),
                    mode=config.get("mode", "talk"),
                    streamer=config.get("streamer"),
                    on_clip=on_clip,
                    cancel_event=cancel_event,
                )
                loop.call_soon_threadsafe(run_state.push, {"type": "done", "count": len(produced)})
        except RunCancelled:
            loop.call_soon_threadsafe(run_state.push, {"type": "stopped"})
        except Exception as e:
            traceback.print_exc()
            loop.call_soon_threadsafe(run_state.push, {"type": "error", "message": str(e)})
        finally:
            sys.stdout = old_stdout
            run_lock.release()
            run_state.finish()

    threading.Thread(target=worker, daemon=True).start()
    await _pump_subscriber(ws, my_queue)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
