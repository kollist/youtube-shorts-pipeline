"""
clip_from_short.py
Puts an already-finished vertical short into the KadClipper template (blurred backdrop, handle pill, hook line, karaoke captions, progress bar,
follow card) and files it with the other clips in output/, where it is reviewed and posted like any clip (always to the template's account).

    python clip_from_short.py my_short.mp4 ["hook line"]
"""

import json
import re
import sys
from pathlib import Path

import clipper_template
import cut_clips

OUT = Path(__file__).parent / "output"
CAPTION_MARGIN_V = 480            # captions sit over the lower part of the (smaller) short


def _hook(text: str, fallback: str) -> tuple[str, str]:
    """(title, description) from what is said in the short. Falls back to the file name when there is no speech or no model is reachable."""
    if len(text.split()) >= 4:
        try:
            from series import _llm_json
            out = _llm_json("You write the hook line for a GTA 6 gaming short. Respond with JSON: {\"title\": \"3-7 words, plain, curiosity-driven, no hashtags, no emoji\", \"description\": \"one short sentence\"}.",
                            f"What is said in the short:\n{text[:1500]}")
            t = re.sub(r"\s+", " ", str(out.get("title", ""))).strip()
            if t:
                return t[:70], str(out.get("description", "")).strip()[:200] or t
        except Exception as e:
            print(f"[short] no hook written ({e}); using the file name")
    return fallback, fallback


def make(src: str | Path, title: str = "", out_dir: Path = OUT, captions: bool = True, gta_tag: bool | None = None, layout: str | None = None) -> dict:
    src = Path(src)
    out_dir.mkdir(parents=True, exist_ok=True)
    dur = cut_clips._ffprobe_duration(src)
    segments = []
    try:
        from transcribe import transcribe
        segments = transcribe(str(src))                           # still needed for the hook line, even when the captions are off
    except Exception as e:
        print(f"[short] could not transcribe ({e}); no captions")
    said = " ".join(s["text"] for s in segments)
    nice = re.sub(r"[_\-]+", " ", src.stem).strip().title()
    desc = ""
    if not title.strip():
        title, desc = _hook(said, nice)
    desc = desc or title
    w, h = cut_clips._ffprobe_resolution(src)
    portrait = h > w * 1.3                                       # a vertical short is shrunk into a box; a wide video gets the normal full-width template layout
    cfg = {**clipper_template.load(), "enabled": True}
    if gta_tag is not None:                                      # None = whatever the template is set to
        cfg["gta_tag"] = gta_tag
    if layout in ("normal", "split"):                            # None = whatever the template is set to
        cfg["layout"] = layout
    if portrait:
        cfg["layout"] = "normal"                                 # the face-on-top layout is for wide streams
        cfg["caption_margin_v"] = CAPTION_MARGIN_V
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", src.stem)[:40] or "short"
    n = 1
    while (out_dir / f"short_{stem}_clip{n:02d}.mp4").exists() or (out_dir / f"short_{stem}_clip{n:02d}.json").exists():
        n += 1
    clip_id = f"short_{stem}_clip{n:02d}"
    out_video = out_dir / f"{clip_id}.mp4"
    sub = None
    if captions and any(s.get("words") for s in segments):
        sub = cut_clips.build_subtitle_file(segments, 0.0, max(0.5, dur - 2.5), out_dir / clip_id, 1080, 1920, 64, 170, tpl=cfg, title=title, duration=dur)
    elif title:                                                  # no speech: the hook line alone
        ass = clipper_template.ass_header(cfg) + (clipper_template.title_line(title, dur) or "") + "\n"
        sub = out_dir / f"{clip_id}.ass"; sub.write_text(ass, encoding="utf-8")
    cut_clips.cut_clip(src, 0.0, dur, out_video, subtitle_path=str(sub) if sub else None, template_cfg=cfg, template_box=clipper_template.SHORT_BOX if portrait else None)
    meta = {"video_path": str(out_video), "title": title, "description": desc, "start": 0.0, "end": dur, "hook_mechanic": "uploaded short", "format": "normal",
            "captions": bool(sub) and captions, "source": "uploaded short", "mode": "upload", "template_account": cfg.get("account", "")}
    (out_dir / f"{clip_id}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return {**meta, "meta_path": str(out_dir / f"{clip_id}.json"), "url": f"/media/output/{out_video.name}"}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    r = make(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
    print(r["video_path"], "|", r["title"])
