"""
wan_batch.py - real AI video for the key scenes of an episode, locally (Wan 2.2 TI2V-5B, MLX 8-bit). Run it with the venv-vid python:

    venv-vid/bin/python wan_batch.py stories/al-khabir/episodes/ep01 [--scenes 9 10 14] [--fast]

A scene opts in with  "video": {"prompt": "what moves", "keep": 1.0}  in story.json. The 11 GB text encoder is loaded ONCE for all the prompts and freed before
any video is made (the stock command reloads it for every clip, ~2 min each); the rest per scene is diffusion + a tiled VAE decode (a 16 GB Mac runs out of
memory on an untiled decode). Clips land in <episode>/motion/sceneN.mp4, trimmed to their clean start (the end of a clip drifts into colour noise);
horror_video.py uses them in place of the picture.

  --fast   320x576, 33 frames, 12 steps, no second guidance pass: ~2.2 min a clip, clean motion ~1 s
  default  480x832, 49 frames, 16 steps, guidance 3: ~13 min a clip, clean motion ~1.5 s
"""
import argparse
import gc
import json
import subprocess
import sys
import time
from pathlib import Path

MODEL = Path(__file__).parent / "models" / "wan22-q8"


class _Done(Exception):
    pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("episode")
    ap.add_argument("--scenes", type=int, nargs="*")
    ap.add_argument("--fast", action="store_true")
    ap.add_argument("--seed", type=int, default=3)
    args = ap.parse_args()
    ep = Path(args.episode).resolve()
    story = json.loads((ep / "story.json").read_text(encoding="utf-8"))
    jobs = [(i, sc) for i, sc in enumerate(story["scenes"], 1) if sc.get("video") and (not args.scenes or i in args.scenes)]
    if not jobs:
        sys.exit('No scene has a "video" prompt (or none of the chosen ones does).')
    (ep / "motion").mkdir(exist_ok=True)

    import mlx.core as mx
    from mlx_video.models.wan_2 import generate as g

    fast = args.fast
    cfg = dict(width=320, height=576, num_frames=33, steps=12, guide=1.0) if fast else dict(width=480, height=832, num_frames=49, steps=16, guide=3.0)
    prompts = [sc["video"]["prompt"] for _, sc in jobs]
    contexts, neg_ctx = {}, {}
    real_load, real_encode = g.load_t5_encoder, g.encode_text
    state = {"enc": None, "pass": 1}

    def load(path, config):
        if state["pass"] == 1:
            if state["enc"] is None:
                print("[wan] loading the text encoder once...", flush=True)
                state["enc"] = real_load(path, config)
            return state["enc"]
        return object()

    def encode(enc, tok, prompt, text_len):
        if state["pass"] == 1:                                   # encode every prompt (and the default negative one) while the encoder is in memory, then stop
            cfgd = json.loads((MODEL / "config.json").read_text(encoding="utf-8"))
            for p in prompts + [prompt, cfgd.get("sample_neg_prompt", "")]:
                if p not in contexts:
                    contexts[p] = real_encode(state["enc"], tok, p, text_len); mx.eval(contexts[p])
            raise _Done()
        return contexts[prompt]

    g.load_t5_encoder, g.encode_text = load, encode

    def run(i, sc, neg):
        out_raw = ep / "motion" / f"_raw{i}.mp4"
        g.generate_video(model_dir=str(MODEL), prompt=sc["video"]["prompt"], negative_prompt=neg, image=str(ep / sc["image"]), width=cfg["width"], height=cfg["height"],
                         num_frames=cfg["num_frames"], steps=cfg["steps"], guide_scale=cfg["guide"], seed=args.seed + i, output_path=str(out_raw), tiling="aggressive")
        return out_raw

    t0 = time.time()
    neg = "" if cfg["guide"] <= 1.0 else None                    # no second guidance pass = no negative prompt needed
    try:
        run(*jobs[0], neg)                                       # pass 1: only gets as far as encoding the text
    except _Done:
        pass
    mx.eval(*contexts.values())
    state["enc"] = None; state["pass"] = 2; gc.collect(); mx.clear_cache()
    print(f"[wan] text encoder done in {time.time() - t0:.0f}s and freed", flush=True)

    for i, sc in jobs:
        t1 = time.time()
        print(f"[wan] scene {i}: {sc['video']['prompt'][:80]}...", flush=True)
        raw = run(i, sc, neg)
        keep = float(sc["video"].get("keep", 0.9 if fast else 1.5))
        out = ep / "motion" / f"scene{i}.mp4"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(raw), "-t", f"{keep}", "-vf", "scale=1080:1920:flags=lanczos", "-c:v", "libx264", "-crf", "18",
                        "-pix_fmt", "yuv420p", str(out)], check=True)
        raw.unlink(missing_ok=True)
        print(f"[wan] scene {i} done in {time.time() - t1:.0f}s -> {out}", flush=True)
    print(f"[wan] all done in {time.time() - t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
