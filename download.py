"""
download.py
Downloads a YouTube (or any yt-dlp-supported) video into the input/ directory.
Called automatically by pipeline.py when you pass a URL instead of a local file.

Usage (standalone):
    python download.py https://www.youtube.com/watch?v=XXXXXXXXXXX

Requires yt-dlp:
    pip install yt-dlp
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import re

import yt_dlp

from run_control import RunCancelled


def _has_audio_stream(path: str) -> bool:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index",
         "-of", "csv=p=0", path],
        capture_output=True, text=True,
    )
    return bool(result.stdout.strip())


def _download_live_tail(info: dict, minutes: int, out_dir: str) -> str:
    """The last `minutes` of a stream that is still running. YouTube keeps about the last hour of a live stream in its HLS playlist, so the newest part is
    cut straight out of it with ffmpeg (yt-dlp cannot take a section of a running stream). Stays ~30 s behind the live edge. Max = what the playlist holds."""
    import subprocess
    import urllib.request
    hls = [f for f in info["formats"] if "m3u8" in (f.get("protocol") or "")]
    vid = sorted([f for f in hls if f.get("vcodec") not in (None, "none") and (f.get("height") or 0) <= 1080], key=lambda f: (f.get("height") or 0, f.get("tbr") or 0))
    aud = sorted([f for f in hls if f.get("vcodec") in (None, "none") and (f.get("height") is None)], key=lambda f: f.get("abr") or f.get("tbr") or 0)
    if not vid:
        raise RuntimeError("This live stream offers no HLS video to take the last minutes from.")
    hdrs = {**(info.get("http_headers") or {}), **(vid[-1].get("http_headers") or {})}
    hdrs.setdefault("User-Agent", "Mozilla/5.0")
    def get(url_: str) -> bytes:                                  # same headers yt-dlp itself would send; without them the server can answer 401
        return urllib.request.urlopen(urllib.request.Request(url_, headers=hdrs), timeout=30).read()
    def segments(fmt: dict) -> list[tuple[int, float, str]]:
        """(media sequence number, duration, url) per segment. The sequence number is what lines the video and audio playlists up with each other."""
        lines = get(fmt["url"]).decode().splitlines()
        seq = next((int(m.group(1)) for ln in lines if (m := re.match(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", ln))), 0)
        out_ = []
        for i, ln in enumerate(lines):
            if (m := re.match(r"#EXTINF:([\d.]+)", ln)) and i + 1 < len(lines):
                out_.append((seq, float(m.group(1)), lines[i + 1]))
                seq += 1
        return out_

    vseg = segments(vid[-1])
    aseg = segments(aud[-1]) if aud else []                       # fetched back to back with the video playlist, so both describe the same moment of the stream
    window = sum(d for _, d, _ in vseg)
    take = min(minutes * 60.0, max(30.0, window - 40))
    skip_end = 30.0                                               # the newest seconds are not fully written yet
    print(f"[download] live stream: the playlist holds {window / 60:.0f} min; taking the last {take / 60:.0f} min (30 s behind the live edge)")

    def tail(segs: list[tuple[int, float, str]]) -> list[tuple[int, str]]:
        out_, acc, drop = [], 0.0, 0.0
        for n, d, u in reversed(segs):                           # walk back from the end: skip the newest 30 s, then collect `take` seconds
            if drop < skip_end:
                drop += d; continue
            out_.append((n, u)); acc += d
            if acc >= take:
                break
        return out_[::-1]

    import tempfile
    from concurrent.futures import ThreadPoolExecutor
    title = re.sub(r"[^A-Za-z0-9]+", "_", info.get("title", "live"))[:60].strip("_")
    out = Path(out_dir) / f"{title}_live_last{int(take / 60)}min.mp4"

    def grab(url_: str) -> bytes:
        for attempt in range(4):
            try:
                return get(url_)
            except Exception:
                if attempt == 3:
                    raise
        return b""

    with tempfile.TemporaryDirectory() as tmp:
        files = []
        vtail = tail(vseg)
        vseqs = {n for n, _ in vtail}
        for name, fmt in (("v", vid[-1]), ("a", aud[-1] if aud else None)):
            if fmt is None:
                continue
            if name == "v":
                urls = [u for _, u in vtail]
            else:
                # The audio must come from exactly the same segments as the video (same media-sequence numbers). Working out its own "last N minutes" shifted
                # it by a few seconds, and the merge below then started both tracks at 0, which turned that shift into audio/video drift.
                urls = [u for n, _, u in aseg if n in vseqs] or [u for _, u in tail(aseg)]
            f = Path(tmp) / f"{name}.ts"
            with ThreadPoolExecutor(16) as ex, open(f, "wb") as fh:  # many segments at once: the stream is fetched far faster than it was played
                for chunk in ex.map(grab, urls):
                    fh.write(chunk)
            files.append(f)
            print(f"[download] {name}: {len(urls)} segments")

        def start_of(f: Path) -> float:
            r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0" if f.name.startswith("a") else "v:0", "-show_entries", "stream=start_time", "-of", "csv=p=0", str(f)],
                               capture_output=True, text=True)
            try:
                return float(r.stdout.strip().splitlines()[0])
            except (ValueError, IndexError):
                return 0.0

        # ffmpeg zeroes every input on its own, so two separately downloaded tracks lose whatever gap there really was between them. Put that gap back
        # with -itsoffset (each track's own clock start minus the earliest one), then drop any audio-less lead-in with the shorter of the two.
        starts = [start_of(f) for f in files]
        base = min(starts)
        cmd = ["ffmpeg", "-y", "-v", "error"]
        for f, st in zip(files, starts):
            cmd += ["-itsoffset", f"{st - base:.3f}", "-i", str(f)]
        cmd += ["-map", "0:v:0"] + (["-map", "1:a:0"] if len(files) > 1 else ["-map", "0:a?"]) + ["-c", "copy", "-movflags", "+faststart", str(out)]
        if len(files) > 1:
            print(f"[download] track start gap: audio {starts[1] - starts[0]:+.3f}s vs video")
        subprocess.run(cmd, check=True)
    return str(out)


def download_video(url: str, out_dir: str = "input", cancel_event=None, on_progress=None) -> str:
    """Download a video from url into out_dir, return the local file path.
    on_progress(percent) is called periodically during the download (percent
    is None if yt-dlp can't report a total size yet, e.g. right at the start)."""
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    live_minutes = None
    m_live = re.search(r"#live=(\d+)$", url)                       # "...watch?v=ID#live=60": only the last 60 minutes (of a stream that is still running, or of a finished one)
    if m_live:
        live_minutes, url = int(m_live.group(1)), url[:m_live.start()]

    def _hook(status: dict) -> None:
        # yt-dlp calls progress_hooks repeatedly during a download; raising
        # its own DownloadCancelled here is the supported way to abort a
        # download cleanly mid-flight instead of leaving a partial file and
        # internal state in a weird spot.
        if cancel_event is not None and cancel_event.is_set():
            raise yt_dlp.utils.DownloadCancelled("Run stopped by user.")
        if on_progress and status.get("status") == "downloading":
            total = status.get("total_bytes") or status.get("total_bytes_estimate")
            percent = round(status.get("downloaded_bytes", 0) / total * 100, 1) if total else None
            on_progress(percent)

    ydl_opts = {
        # Instagram/Facebook CDNs drop long single connections ("Broken pipe"): fetch in 10 MB pieces and retry each one.
        "http_chunk_size": 10 * 1024 * 1024,
        "retries": 10,
        "fragment_retries": 10,
        "file_access_retries": 3,
        "socket_timeout": 30,
        # bestvideo*+bestaudio (vs. restricting to ext=mp4/m4a) matches far
        # more codec pairings before falling back to "best" - a video with no
        # combined-format option above ~1080p (common for 4K YouTube uploads)
        # would otherwise fail that stricter pair and "best" would silently
        # resolve to a video-only stream, since ffmpeg then has nothing to mux
        # the missing audio track from.
        "format": "bestvideo*+bestaudio/best",
        "outtmpl": str(Path(out_dir) / "%(title)s.%(ext)s"),
        "merge_output_format": "mp4",
        "restrictfilenames": True,  # sanitise title so it's safe as a filename
        # YouTube extraction needs a JS runtime to solve player challenges; yt-dlp
        # only enables "deno" by default, which usually isn't installed. Fall back
        # to node (commonly already present) to avoid 403s on the video/audio formats.
        "js_runtimes": {"deno": {}, "node": {}},
        # The runtime also needs yt-dlp's challenge-solver script (EJS); without
        # it the player's "n" challenge fails and only thumbnails come back.
        "remote_components": ["ejs:github"],
        "progress_hooks": [_hook],
    }

    # YouTube often answers anonymous requests with "Sign in to confirm you're
    # not a bot". Passing a logged-in session's cookies gets past it. A
    # Netscape-format cookies file (YT_COOKIES_FILE, default youtube_cookies.txt
    # if present) or a browser to read them from (YT_COOKIES_BROWSER=chrome).
    cookies_file = os.environ.get("YT_COOKIES_FILE") or "youtube_cookies.txt"
    cookies_browser = os.environ.get("YT_COOKIES_BROWSER")
    if cookies_browser:
        ydl_opts["cookiesfrombrowser"] = (cookies_browser,)
    elif Path(cookies_file).is_file():
        ydl_opts["cookiefile"] = cookies_file

    if live_minutes:
        probe_opts = {k: v for k, v in ydl_opts.items() if k not in ("progress_hooks",)}
        with yt_dlp.YoutubeDL(probe_opts) as py:
            pinfo = py.extract_info(url, download=False)
        if pinfo.get("is_live"):
            return _download_live_tail(pinfo, live_minutes, out_dir)
        total = float(pinfo.get("duration") or 0)                  # a finished video: the last N minutes of it
        start = max(0.0, total - live_minutes * 60)
        print(f"[download] taking minutes {start / 60:.0f}-{total / 60:.0f} of the video")
        ydl_opts["download_ranges"] = yt_dlp.utils.download_range_func(None, [(start, total)])
        ydl_opts["force_keyframes_at_cuts"] = True
        ydl_opts["outtmpl"] = str(Path(out_dir) / ("%(title)s_last" + str(live_minutes) + "min.%(ext)s"))
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
    except yt_dlp.utils.DownloadCancelled:
        raise RunCancelled("Run stopped by user.")

    downloads = info.get("requested_downloads", [])
    if downloads and "filepath" in downloads[0]:
        video_path = downloads[0]["filepath"]
    else:
        # fallback: reconstruct expected path from template
        video_path = ydl.prepare_filename(info).rsplit(".", 1)[0] + ".mp4"

    # A video+audio merge that silently didn't happen (out of disk space,
    # ffmpeg missing, a postprocessor error) leaves yt-dlp's separate
    # video-only fragment sitting at this same "final" path instead of a
    # merged file - transcription would otherwise fail on it much later with
    # an opaque error deep inside faster-whisper's audio decoding.
    if not live_minutes:
        d = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,duration", "-of", "csv=p=0", video_path], capture_output=True, text=True).stdout.split()
        vd = [float(x.split(",")[1]) for x in d if x.startswith("video,") and x.split(",")[1].replace(".", "").isdigit()]
        ad = [float(x.split(",")[1]) for x in d if x.startswith("audio,") and x.split(",")[1].replace(".", "").isdigit()]
        if vd and ad and vd[0] < ad[0] - 3:                         # a cut-off download (the connection dropped part-way) plays fine for a while, then breaks the editor
            Path(video_path).unlink(missing_ok=True)
            raise RuntimeError(f"The download came out incomplete (video {vd[0]:.0f}s, audio {ad[0]:.0f}s) - try the link again.")
    if not _has_audio_stream(video_path):
        raise RuntimeError(
            f"Downloaded '{Path(video_path).name}' has no audio track - the video+audio "
            f"merge likely failed (check disk space and that ffmpeg is on PATH). Delete "
            f"this file and try the download again."
        )

    # Who/where this came from, so clips cut from it can be tracked by streamer
    # later without anyone having to type it in (pipeline.py reads this back).
    source_info = {
        "url": info.get("webpage_url") or url,
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "upload_date": info.get("upload_date"),
    }
    with open(Path(video_path).with_suffix(".source.json"), "w", encoding="utf-8") as f:
        json.dump(source_info, f, ensure_ascii=False, indent=2)

    return video_path


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python download.py <youtube-url>")
        sys.exit(1)
    path = download_video(sys.argv[1])
    print(f"Downloaded -> {path}")
