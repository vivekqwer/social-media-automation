"""Render a cinematic food film (worker/film_maker.py runs this in its own process).

  python film_render.py --project DIR --ffmpeg PATH --cues
  python film_render.py --project DIR --ffmpeg PATH --size 1080x1920 --probe 0,1,5.5 --captions short
  python film_render.py --project DIR --ffmpeg PATH --size 1080x1920 --out film.mp4 --audio audio/mix.m4a --captions short

The same chunked method as the cinematic-skill's render.py (vendor/cinematic_film/scripts/render.py): each worker
process builds the film, renders a range of frames and pipes raw RGB into its own ffmpeg; the chunks are joined
without encoding again and the soundtrack is muxed. Differences: the burned-in captions are composited in the same
pass (no second encode), the ffmpeg path is passed in (the helper's own ffmpeg), the encode is "veryfast" at CRF 20
(YouTube encodes it again anyway), and "short" is a caption layout for 9:16 (bigger words, above the Shorts buttons).
Its own process, so a crash or a missing skia never touches the helper.
"""
import argparse
import importlib.util
import json
import multiprocessing as mp
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor" / "cinematic_film" / "scripts"
sys.path.insert(0, str(VENDOR))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # film_overlay
HIDE = {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW


def load_scene(project: pathlib.Path):
    path = project / "scene.py"
    spec = importlib.util.spec_from_file_location("scene", path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(project))
    spec.loader.exec_module(mod)
    return mod


MAX_BLUR = 3  # motion-blur sub-frames per frame (the engine allows 8; a fast whip at 8 costs 8 frames of drawing)


def make(project: pathlib.Path, size: str):
    import math

    from engine import Doc, Renderer, clamp
    w, h = map(int, size.lower().split("x"))
    doc = Doc(project)
    film = load_scene(project).build_film(doc)
    if os.environ.get("FILM_FAST") == "1":
        film.look["glow"] = 0  # the glow pass (a blur of every frame) is the first thing a slow PC drops

    class Lean(Renderer):
        def frame(self, n):  # the engine's frame(), with at most MAX_BLUR sub-frames (a slow PC renders it in time)
            import numpy as np
            f = self.film
            t = n / f.fps
            sp = f.screen_speed(t) * self.s
            k = int(clamp(math.ceil(sp / (6 * max(self.s, 0.5))), 1, MAX_BLUR))
            if k == 1:
                img = self.draw_world(t).astype(np.float32)
            else:
                acc = np.zeros((self.H, self.W, 3), np.float32)
                for i in range(k):
                    acc += self.draw_world(t + (i / k - 0.5) * 0.5 / f.fps)
                img = acc / k
            return self.post(img, n)

    return film, Lean(film, w, h, doc), doc


def caption_layer(style: str, w: int, h: int, timing: dict, fonts: str):
    """(captions object or None, band top row). 'short' = 9:16 layout; others are the skill's own styles."""
    if style == "none":
        return None, h
    import captions as C
    if style != "short":
        return C.Captions(style, w, h, timing, fonts), int(h * 0.74)
    C.MAX_WORDS["short"] = 3
    from engine import HILITE, draw_text, ease_out_cubic, paint, ramp, text_width
    import skia

    class Short(C.Captions):
        def _short(self, cv, c, t):
            size = self.W * 0.083
            y = self.H * 0.705
            f = "cond"
            words = [wd.upper() for wd, _ in c["words"]]
            gap = size * 0.26
            widths = [text_width(self.res, wd, size, f, 0.03) for wd in words]
            total = sum(widths) + gap * (len(words) - 1)
            if total > self.W * 0.9:  # long words: smaller, never off the frame
                k = self.W * 0.9 / total
                size, gap, widths, total = size * k, gap * k, [x * k for x in widths], total * k
            x = self.W / 2 - total / 2
            a = ramp(t, c["t0"] - 0.05, 0.1)
            cur = max(i for i, (_, wt) in enumerate(c["words"]) if wt <= t + 0.02) if t >= c["words"][0][1] else 0
            pad = size * 0.32
            cv.drawRoundRect(skia.Rect.MakeXYWH(x - pad, y - size * 0.98, total + 2 * pad, size * 1.3), size * 0.12, size * 0.12,
                             paint((10, 9, 8), 0.66 * a))
            for i, (wd, ww) in enumerate(zip(words, widths)):
                if i == cur:
                    u = ease_out_cubic(ramp(t, c["words"][i][1], 0.1))
                    box = skia.Rect.MakeXYWH(x - size * 0.1, y - size * 0.8, (ww + size * 0.2) * u, size * 0.94)
                    draw_text(cv, self.res, wd, x, y, size, f, (250, 247, 240), a, 0.03)
                    cv.drawRect(box, paint(HILITE, 0.96 * a))
                    cv.save()
                    cv.clipRect(box)
                    draw_text(cv, self.res, wd, x, y, size, f, (18, 16, 14), a, 0.03)
                    cv.restore()
                else:
                    cv.save()
                    cv.translate(size * 0.04, size * 0.06)
                    draw_text(cv, self.res, wd, x, y, size, f, (0, 0, 0), 0.6 * a, 0.03)
                    cv.restore()
                    draw_text(cv, self.res, wd, x, y, size, f, (250, 247, 240), a, 0.03)
                x += ww + gap

    return Short("short", w, h, timing, fonts), int(h * 0.58)


def composite(frame, cap, y0, t):
    import numpy as np
    if cap is None:
        return frame
    layer = cap.layer(t)
    if layer is None:
        return frame
    frame = frame.copy()
    a = layer[y0:, :, 3:4].astype(np.float32) * (1 / 255.0)
    frame[y0:] = np.clip(frame[y0:].astype(np.float32) * (1 - a) + layer[y0:, :, :3], 0, 255).astype(np.uint8)
    return frame


def worker(args):
    global MAX_BLUR
    project, size, f0, f1, out, crf, ffmpeg, style = args
    project = pathlib.Path(project)
    if os.environ.get("FILM_FAST") == "1":
        MAX_BLUR = 2
    film, r, doc = make(project, size)
    cap, y0 = caption_layer(style, r.W, r.H, doc.timing, str(project / "fonts"))
    ff = subprocess.Popen([ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{r.W}x{r.H}",
                           "-r", str(film.fps), "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                           "-threads", "2", "-pix_fmt", "yuv420p", str(out)], stdin=subprocess.PIPE, **HIDE)
    t0 = time.time()
    prog = pathlib.Path(str(out) + ".prog")  # frames done so far (the helper reads it for the card's "rendering n%")
    for n in range(f0, f1):
        ff.stdin.write(composite(r.frame(n), cap, y0, n / film.fps).tobytes())
        if (n - f0) % 15 == 14:
            prog.write_text(str(n - f0 + 1), encoding="utf-8")
    prog.write_text(str(f1 - f0), encoding="utf-8")
    ff.stdin.close()
    if ff.wait() != 0:
        raise RuntimeError(f"ffmpeg failed for chunk {out}")
    return f0, f1, time.time() - t0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--ffmpeg", required=True)
    ap.add_argument("--size", default="1080x1920", help="size of the finished video")
    ap.add_argument("--render-size", default="", help="draw at this size and scale up to --size (a slow PC)")
    ap.add_argument("--probe", default="")
    ap.add_argument("--cues", action="store_true")
    ap.add_argument("--out", default="")
    ap.add_argument("--audio", default="")
    ap.add_argument("--captions", default="short", choices=["short", "highlighter", "clean", "redbar", "none"])
    ap.add_argument("--workers", type=int, default=0)
    ap.add_argument("--crf", type=int, default=23)  # the film grain makes files big: 23 keeps a 45 s Short near 25 MB
    ap.add_argument("--fast", action="store_true", help="a slow PC: no glow pass, at most 2 motion-blur sub-frames")
    ap.add_argument("--footage", default="", help="a footage film: base.mp4 under the overlay (worker/film_overlay.py)")
    ap.add_argument("--plan", default="", help="with --footage: the overlay plan (film_plan.footage_plan)")
    ap.add_argument("--still", default="", help="with --footage: times of single frames to write to out/probe")
    a = ap.parse_args()
    if a.footage:
        import film_overlay as fo
        proj = pathlib.Path(a.project).resolve()
        rsize = a.render_size or a.size
        if a.still:
            (proj / "out" / "probe").mkdir(parents=True, exist_ok=True)
            for ts in [float(x) for x in a.still.split(",") if x.strip()]:
                fo.still(proj, pathlib.Path(a.footage), pathlib.Path(a.plan), rsize, ts, proj / "out" / "probe" / f"t{ts:07.2f}.png", a.ffmpeg)
            print("stills done")
            return
        out = pathlib.Path(a.out)
        out = out if out.is_absolute() else proj / out
        audio = pathlib.Path(a.audio) if a.audio else None
        audio = audio if (audio is None or audio.is_absolute()) else proj / audio
        fo.render(proj, pathlib.Path(a.footage), pathlib.Path(a.plan), a.size, rsize, out, audio, a.ffmpeg,
                  a.workers or max(1, (os.cpu_count() or 2) // 2), a.crf)
        return
    if a.fast:
        global MAX_BLUR
        MAX_BLUR = 2
        os.environ["FILM_FAST"] = "1"  # (the pool's worker processes read it)
    proj = pathlib.Path(a.project).resolve()
    if a.cues:
        from engine import Doc
        film = load_scene(proj).build_film(Doc(proj))
        (proj / "sfx_cues.json").write_text(json.dumps({"duration": film.duration, "cues": film.all_cues(),
                                                        "room_tone": film.room_tone}, indent=1), encoding="utf-8")
        print(f"cues: {len(film.all_cues())}")
        return
    rsize = a.render_size or a.size
    if a.probe:
        from PIL import Image
        film, r, doc = make(proj, rsize)
        cap, y0 = caption_layer(a.captions, r.W, r.H, doc.timing, str(proj / "fonts"))
        pdir = proj / "out" / "probe"
        pdir.mkdir(parents=True, exist_ok=True)
        for ts in [float(x) for x in a.probe.split(",") if x.strip()]:
            n = min(int(round(ts * film.fps)), int(film.duration * film.fps) - 1)
            Image.fromarray(composite(r.frame(n), cap, y0, n / film.fps)).save(pdir / f"t{ts:07.2f}.png")
        print(f"probe: {pdir}")
        return
    from engine import Doc
    film = load_scene(proj).build_film(Doc(proj))
    fps = film.fps
    n = int(round(film.duration * fps))
    k = max(1, min(a.workers or max(1, (os.cpu_count() or 2) // 2), 6, n // 30 or 1))  # half: the PC stays usable
    work = proj / "out" / "chunks"
    work.mkdir(parents=True, exist_ok=True)
    for old in list(work.glob("*.mp4")) + list(work.glob("*.prog")):
        old.unlink()
    bounds = [n * i // k for i in range(k + 1)]
    jobs = [(str(proj), rsize, bounds[i], bounds[i + 1], str(work / f"c{i:03d}.mp4"), a.crf - 2, a.ffmpeg, a.captions)
            for i in range(k)]
    t0 = time.time()
    print(f"rendering {n} frames ({n / fps:.1f}s) at {rsize} on {k} workers", flush=True)
    with mp.get_context("spawn").Pool(k) as pool:
        for b0, b1, dt in pool.imap_unordered(worker, jobs):
            print(f"  frames {b0}-{b1}: {dt:.0f}s", flush=True)
    lst = work / "list.txt"
    lst.write_text("".join(f"file '{pathlib.Path(j[4]).as_posix()}'\n" for j in jobs), encoding="utf-8")
    out = pathlib.Path(a.out)
    out = out if out.is_absolute() else proj / out
    cmd = [a.ffmpeg, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
    if a.audio:
        audio = pathlib.Path(a.audio)
        audio = audio if audio.is_absolute() else proj / audio
        cmd += ["-i", str(audio), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "192k", "-shortest"]
    if rsize != a.size:  # drawn smaller: scaled up once here (lanczos), the only second encode
        w, h = a.size.lower().split("x")
        cmd += ["-vf", f"scale={w}:{h}:flags=lanczos", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(a.crf),
                "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-c:v", "copy"]
    cmd += ["-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True, **HIDE)
    print(f"wrote {out} ({n} frames in {time.time() - t0:.0f}s)", flush=True)


if __name__ == "__main__":
    main()
