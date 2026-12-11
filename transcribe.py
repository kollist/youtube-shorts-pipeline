"""
transcribe.py
Transcribes a long video into a timestamped transcript using faster-whisper.

Usage:
    python transcribe.py input/myvideo.mp4

Output:
    transcripts/myvideo.json   -> list of {start, end, text} segments
"""

import os
import sys
import json
import subprocess
import tempfile
import time
from pathlib import Path

from faster_whisper import WhisperModel

from run_control import check_cancelled

# "small" is a good speed/accuracy tradeoff for clip-selection purposes.
# Bump to "medium" or "large-v3" if your CPU/GPU can handle it and you want
# cleaner captions. On CPU-only machines, "small" or "base" is far more
# realistic for a daily pipeline.
MODEL_SIZE = "small"

# Oversubscribing threads is slower, not faster: on a 10-core M-series Mac
# (4 performance + 6 efficiency) 4 threads benchmarked ~2x faster than 8.
CPU_THREADS = 4


def _segment_to_dict(seg, offset: float = 0.0) -> dict:
    return {
        "start": round(seg.start + offset, 2),
        "end": round(seg.end + offset, 2),
        "text": seg.text.strip(),
        "words": [
            {"start": round(w.start + offset, 3), "end": round(w.end + offset, 3), "text": w.word.strip()}
            for w in (seg.words or [])
        ],
    }


def _partial_path(video_path: Path, out_dir: str = "transcripts") -> Path:
    return Path(out_dir) / f"{video_path.stem}.partial.json"


def _write_partial(path: Path, model_size: str, segments: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"model": model_size, "segments": segments}, f, ensure_ascii=False)
    tmp.replace(path)  # atomic: a crash mid-write never corrupts the last good save


def transcribe(video_path: str, model_size: str = MODEL_SIZE, cancel_event=None) -> list[dict]:
    video_path = Path(video_path)
    if not video_path.exists():
        raise FileNotFoundError(f"Video not found: {video_path}")

    # Progress is saved to transcripts/<name>.partial.json every ~30s, so a
    # stop, crash or dropped connection on a multi-hour video resumes where it
    # left off instead of starting over. Removed once the run completes.
    partial = _partial_path(video_path)
    results: list[dict] = []
    resume_from = 0.0
    if partial.exists():
        try:
            saved = json.load(open(partial, encoding="utf-8"))
            if saved.get("model") == model_size and saved.get("segments"):
                results = saved["segments"]
                resume_from = results[-1]["end"]
                print(f"[transcribe] Resuming from {resume_from:.0f}s ({len(results)} segments already done)")
        except (OSError, ValueError, KeyError):
            results, resume_from = [], 0.0

    print(f"[transcribe] Loading Whisper model '{model_size}'...")
    # int8 on CPU is ~2x faster than float32 with negligible accuracy loss;
    # device="auto" still uses a GPU if there is one.
    model = WhisperModel(model_size, device="auto", compute_type="auto", cpu_threads=CPU_THREADS)

    print(f"[transcribe] Transcribing {video_path.name} ... (this can take a while)")
    t0 = time.time()
    # word_timestamps=True is what makes the word-by-word karaoke captions in
    # cut_clips.py possible. The other options are speed:
    #  - vad_filter skips silence/music instead of running the model on it
    #  - beam_size=1 (greedy) is several times faster than the default 5
    #  - condition_on_previous_text=False stops the model feeding itself its own
    #    text, which is slower and is what causes repeat-loop hallucinations
    kwargs = dict(
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500},
        beam_size=1,
        condition_on_previous_text=False,
    )
    if resume_from > 0:
        kwargs["clip_timestamps"] = str(resume_from)
    segments, info = model.transcribe(str(video_path), **kwargs)

    total = getattr(info, "duration", 0) or 0
    last_report = last_save = t0
    try:
        for seg in segments:
            check_cancelled(cancel_event)
            results.append(_segment_to_dict(seg))
            now = time.time()
            if now - last_save >= 30:
                last_save = now
                _write_partial(partial, model_size, results)
            if total and now - last_report >= 30:
                last_report = now
                print(f"[transcribe] {seg.end / total * 100:.1f}% ({seg.end:.0f}s / {total:.0f}s, "
                      f"{len(results)} segments, {(now - t0) / 60:.1f} min elapsed)")
    except BaseException:
        if results:
            _write_partial(partial, model_size, results)
            print(f"[transcribe] Stopped early - progress saved, run again to resume ({len(results)} segments).")
        raise

    partial.unlink(missing_ok=True)
    print(f"[transcribe] Done in {time.time() - t0:.1f}s. "
          f"Detected language: {info.language} "
          f"({len(results)} segments)")
    return results


def transcribe_windows(
    video_path: str,
    windows: list[dict],
    model_size: str = MODEL_SIZE,
    cancel_event=None,
) -> list[dict]:
    """Transcribe only the given [start, end] windows of a long video (e.g. the
    loud moments found by highlights.py) instead of the whole thing. Returned
    timestamps are absolute positions in the full video, same as transcribe()."""
    video_path = Path(video_path)
    if not video_path.exists():
        raise FileNotFoundError(f"Video not found: {video_path}")

    print(f"[transcribe] Loading Whisper model '{model_size}'...")
    model = WhisperModel(model_size, device="auto", compute_type="auto")

    results: list[dict] = []
    t0 = time.time()
    with tempfile.TemporaryDirectory() as tmp:
        for i, w in enumerate(windows, 1):
            check_cancelled(cancel_event)
            wav = Path(tmp) / f"window_{i}.wav"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-ss", str(w["start"]), "-t", str(w["end"] - w["start"]),
                 "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", str(wav)],
                check=True,
            )
            print(f"[transcribe] Window {i}/{len(windows)} ({w['start']:.0f}s-{w['end']:.0f}s)...")
            segments, _ = model.transcribe(str(wav), word_timestamps=True)
            for seg in segments:
                check_cancelled(cancel_event)
                results.append(_segment_to_dict(seg, offset=w["start"]))

    print(f"[transcribe] Done in {time.time() - t0:.1f}s ({len(results)} segments "
          f"across {len(windows)} windows).")
    return results


def save_transcript(video_path: str, segments: list[dict], out_dir: str = "transcripts") -> str:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = Path(video_path).stem
    out_path = out_dir / f"{stem}.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(segments, f, ensure_ascii=False, indent=2)
    print(f"[transcribe] Saved transcript -> {out_path}")
    return str(out_path)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python transcribe.py <video_path> [model_size]")
        sys.exit(1)

    video_path = sys.argv[1]
    model_size = sys.argv[2] if len(sys.argv) > 2 else MODEL_SIZE

    segments = transcribe(video_path, model_size)
    save_transcript(video_path, segments)
