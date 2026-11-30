"""The footage film's top layer: hook words, highlighter labels, years, the India map card, the payoff title and the
captions, drawn with Skia over real camera footage (base.mp4) and encoded with the soundtrack.

Text is shaped with HarfBuzz (uharfbuzz) and drawn as positioned glyphs, so Devanagari matras and conjuncts come out
right (Skia's own drawString does not shape: checked 30 Nov 2026, "क्या" / "क्षत्रिय" broke without it). Each text
is split into runs by script: Devanagari in Noto Sans Devanagari (OFL), the rest in Anton / Noto Sans (OFL).

  film_render.py --project DIR --ffmpeg PATH --footage base.mp4 --plan overlay.json --size 1080x1920
                 [--render-size 720x1280] --out film.mp4 --audio audio/mix.m4a     (film_render passes it here)
"""
import json
import math
import os
import pathlib
import re
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
FONTS = ROOT / "fonts"
HIDE = {"creationflags": 0x08000000} if os.name == "nt" else {}
DEVA = re.compile(r"[ऀ-ॿ‌‍]")
YELLOW, INK, WHITE = (246, 206, 46), (20, 18, 16), (250, 247, 240)


def _ease(x):
    x = max(0.0, min(1.0, x))
    return 1 - (1 - x) ** 3


def _ramp(t, t0, d):
    return max(0.0, min(1.0, (t - t0) / d)) if d > 0 else float(t >= t0)


class Shaper:
    """HarfBuzz shaping + Skia glyph drawing, one font per script run."""

    def __init__(self, latin: str = "Anton-Regular.ttf", deva: str = "NotoSansDevanagari-Bold.ttf"):
        import skia
        import uharfbuzz as hb

        self.skia, self.hb = skia, hb
        self.fonts = {}
        for key, name in (("latin", latin), ("deva", deva)):
            path = FONTS / name
            data = path.read_bytes()
            face = hb.Face(data)
            self.fonts[key] = (hb.Font(face), face.upem, skia.Typeface.MakeFromFile(str(path)))

    @staticmethod
    def runs(text: str):
        out, cur, kind = [], "", None
        for ch in text:
            k = "deva" if DEVA.match(ch) else ("same" if ch in " ?!,.।-–—'’\"" or ch.isdigit() else "latin")
            if k == "same":
                k = kind or ("deva" if DEVA.search(text) else "latin")
            if kind is not None and k != kind:
                out.append((kind, cur))
                cur = ""
            kind = k
            cur += ch
        if cur:
            out.append((kind, cur))
        return out

    def shape(self, text: str, size: float):
        """[(skia font, glyph ids, x positions)] and the total width."""
        x, parts = 0.0, []
        for kind, run in self.runs(text):
            hbf, upem, tf = self.fonts[kind]
            buf = self.hb.Buffer()
            buf.add_str(run)
            buf.guess_segment_properties()
            self.hb.shape(hbf, buf, {})
            k = size / upem
            gl, pts = [], []
            for info, pos in zip(buf.glyph_infos, buf.glyph_positions):
                gl.append(info.codepoint)
                pts.append(self.skia.Point(x + pos.x_offset * k, -pos.y_offset * k))
                x += pos.x_advance * k
            font = self.skia.Font(tf, size)
            font.setSubpixel(True)
            font.setEdging(self.skia.Font.Edging.kAntiAlias)
            parts.append((font, gl, pts))
        return parts, x

    def width(self, text, size):
        return self.shape(text, size)[1]

    def draw(self, c, text, x, y, size, rgb=WHITE, a=1.0, align="center", shadow=0.0):
        parts, w = self.shape(text, size)
        x0 = x - w / 2 if align == "center" else x
        b = self.skia.TextBlobBuilder()
        for font, gl, pts in parts:
            if gl:
                b.allocRunPos(font, gl, pts)
        blob = b.make()
        if blob is None:
            return w
        if shadow:
            p = self.skia.Paint(AntiAlias=True, Color=self.skia.Color(0, 0, 0, int(255 * 0.7 * a)))
            p.setMaskFilter(self.skia.MaskFilter.MakeBlur(self.skia.kNormal_BlurStyle, shadow))
            c.drawTextBlob(blob, x0 + shadow * 0.4, y + shadow * 0.6, p)
        c.drawTextBlob(blob, x0, y, self.skia.Paint(AntiAlias=True, Color=self.skia.Color(*rgb, int(255 * max(0, min(1, a))))))
        return w


class Overlay:
    def __init__(self, plan: dict, timing: dict, W: int, H: int, project: pathlib.Path):
        import skia

        self.skia, self.W, self.H, self.plan, self.timing = skia, W, H, plan, timing
        self.big = Shaper("Anton-Regular.ttf")
        self.cap = Shaper("NotoSans-Bold.ttf")
        self.surface = skia.Surface.MakeRaster(skia.ImageInfo.Make(W, H, skia.ColorType.kRGBA_8888_ColorType,
                                                                   skia.AlphaType.kPremul_AlphaType))
        self.map_img = None
        mp = project / "assets" / "photos" / "MAP.png"
        if mp.exists():
            import numpy as np
            from PIL import Image

            im = Image.open(mp).convert("RGBA")
            self.map_img = skia.Image.fromarray(np.ascontiguousarray(np.asarray(im)), colorType=skia.ColorType.kRGBA_8888_ColorType)
        self.chunks = self._chunks()

    # ---- captions: 3 words at a time, the spoken word swiped yellow
    def _chunks(self):
        out = []
        for seg in self.timing["segments"]:
            words = seg["caption"].replace('"', "").split()
            if not words:
                continue
            lens = [max(1, len(re.findall(r"\w", w))) for w in words]
            tot, acc, wt = sum(lens), 0, []
            for w, n in zip(words, lens):
                wt.append((w, seg["start"] + (seg["end"] - seg["start"]) * acc / tot))
                acc += n
            for i in range(0, len(wt), 3):
                part = wt[i:i + 3]
                out.append({"words": part, "t0": part[0][1], "t1": wt[i + 3][1] if i + 3 < len(wt) else seg["end"] + 0.2})
        return out

    def _caption(self, c, t):
        ch = next((x for x in self.chunks if x["t0"] - 0.05 <= t < x["t1"]), None)
        if ch is None:
            return
        sk = self.skia
        size = self.H * (0.043 if self.H > self.W else 0.06)
        words = [w for w, _ in ch["words"]]
        gap = size * 0.3
        widths = [self.cap.width(w, size) for w in words]
        total = sum(widths) + gap * (len(words) - 1)
        if total > self.W * 0.9:
            k = self.W * 0.9 / total
            size, gap, widths, total = size * k, gap * k, [x * k for x in widths], total * k
        y = self.H * (0.73 if self.H > self.W else 0.88)
        x = self.W / 2 - total / 2
        cur = max(i for i, (_, wt) in enumerate(ch["words"]) if wt <= t + 0.02) if t >= ch["words"][0][1] else 0
        pad = size * 0.35
        c.drawRoundRect(sk.Rect.MakeXYWH(x - pad, y - size * 1.05, total + 2 * pad, size * 1.55), size * 0.15, size * 0.15,
                        sk.Paint(AntiAlias=True, Color=sk.Color(10, 9, 8, 170)))
        for i, (w, ww) in enumerate(zip(words, widths)):
            if i == cur:  # the spoken word: a yellow swipe, the word dark where the swipe has reached
                u = _ease(_ramp(t, ch["words"][i][1], 0.1))
                box = sk.Rect.MakeXYWH(x - size * 0.1, y - size * 0.95, (ww + size * 0.2) * u, size * 1.3)
                self.cap.draw(c, w, x, y, size, WHITE, align="left")
                c.drawRect(box, sk.Paint(AntiAlias=True, Color=sk.Color(*YELLOW, 245)))
                c.save()
                c.clipRect(box)
                self.cap.draw(c, w, x, y, size, INK, align="left")
                c.restore()
            else:
                self.cap.draw(c, w, x, y, size, WHITE, align="left", shadow=size * 0.06)
            x += ww + gap

    # ---- the plan's items
    def _bar_text(self, c, rows, cx, cy, size, a, swipe=1.0):
        sk = self.skia
        y = cy - (len(rows) - 1) * size * 0.62
        for r in rows:
            w = self.big.width(r, size)
            if w > self.W * 0.9:
                size = size * self.W * 0.9 / w
                w = self.big.width(r, size)
            pad = size * 0.18
            c.drawRect(sk.Rect.MakeXYWH(cx - w / 2 - pad, y - size * 0.92, (w + 2 * pad) * swipe, size * 1.18),
                       sk.Paint(AntiAlias=True, Color=sk.Color(*YELLOW, int(240 * a))))
            c.save()
            c.clipRect(sk.Rect.MakeXYWH(cx - w / 2 - pad, y - size * 1.2, (w + 2 * pad) * swipe, size * 1.6))
            self.big.draw(c, r, cx, y, size, INK, a)
            c.restore()
            y += size * 1.24

    def _map(self, c, it, t):
        if self.map_img is None:
            return
        sk = self.skia
        a = _ramp(t, it["t_in"], 0.25) * (1 - _ramp(t, it["t_out"], 0.25))
        if a <= 0:
            return
        w = self.W * it["w"]
        h = w * self.map_img.height() / self.map_img.width()
        x0, y0 = self.W * it["x"] - w / 2, self.H * it["y"] - h / 2
        s = 0.9 + 0.1 * _ease(_ramp(t, it["t_in"], 0.3))
        c.save()
        c.translate(x0 + w / 2, y0 + h / 2)
        c.rotate(-2.5)
        c.scale(s, s)
        c.translate(-w / 2, -h / 2)
        b = w * 0.03
        shadow = sk.Paint(AntiAlias=True, Color=sk.Color(0, 0, 0, int(120 * a)))
        shadow.setMaskFilter(sk.MaskFilter.MakeBlur(sk.kNormal_BlurStyle, b * 2))
        c.drawRect(sk.Rect.MakeXYWH(-b + b, -b + b * 1.5, w + 2 * b, h + 2 * b), shadow)
        c.drawRect(sk.Rect.MakeXYWH(-b, -b, w + 2 * b, h + 2 * b), sk.Paint(AntiAlias=True, Color=sk.Color(245, 241, 232, int(255 * a))))
        ip = sk.Paint(AntiAlias=True)
        ip.setAlphaf(a)
        c.drawImageRect(self.map_img, sk.Rect.MakeXYWH(0, 0, w, h), sk.SamplingOptions(sk.FilterMode.kLinear), ip)
        pa = _ramp(t, it["pin_t"], 0.2) * a
        if pa > 0:
            px, py = w * it["fx"], h * it["fy"]
            ph = ((t - it["pin_t"]) % 1.6) / 1.6
            ring = sk.Paint(AntiAlias=True, Color=sk.Color(200, 30, 24, int(150 * (1 - ph) * pa)))
            ring.setStyle(sk.Paint.kStroke_Style)
            ring.setStrokeWidth(w * 0.008)
            c.drawCircle(px, py, w * (0.015 + 0.05 * ph), ring)
            c.drawCircle(px, py, w * 0.018 * _ease(_ramp(t, it["pin_t"], 0.25)), sk.Paint(AntiAlias=True, Color=sk.Color(200, 30, 24, int(255 * pa))))
            lab = it["place"].upper()
            ls = w * 0.075
            lw = self.big.width(lab, ls)
            lx = px + w * 0.04 if px + w * 0.04 + lw < w else px - w * 0.04 - lw
            self.big.draw(c, lab, lx, py + ls * 0.35, ls, (130, 20, 16), pa, align="left")
        c.restore()

    def layer(self, t):
        """RGBA (premultiplied) layer for time t."""
        sk = self.skia
        with self.surface as c:
            c.clear(sk.Color(0, 0, 0, 0))
            for it in self.plan["items"]:
                k = it["kind"]
                if not (it["t_in"] - 0.01 <= t < it["t_out"] + 0.3):
                    continue
                fade = 1 - _ramp(t, it["t_out"], 0.25)
                size = self.H * it.get("size", 0.05)
                cx, cy = self.W * it.get("x", 0.5), self.H * it.get("y", 0.2)
                if k == "hook":  # there from the very first frame (no fade in), a small pop
                    s = 1.0 + 0.06 * (1 - _ease(_ramp(t, 0.0, 0.25)))
                    self._bar_text(c, it["rows"], cx, cy, size * s, fade)
                elif k in ("label", "title"):
                    if k == "title":
                        c.drawRect(sk.Rect.MakeXYWH(0, cy - size * 1.6, self.W, size * (1.6 + 1.24 * len(it["rows"]))),
                                   sk.Paint(Color=sk.Color(0, 0, 0, int(110 * _ramp(t, it["t_in"], 0.3)))))
                    self._bar_text(c, it["rows"], cx, cy, size, fade * _ramp(t, it["t_in"], 0.08), _ease(_ramp(t, it["t_in"], 0.18)))
                elif k == "year":
                    n = len(it["rows"][0]) * _ramp(t, it["t_in"], 0.35) + 0.999
                    self.big.draw(c, it["rows"][0][:int(n)], cx, cy, size, WHITE, fade, shadow=size * 0.08)
                elif k == "map":
                    self._map(c, it, t)
            self._caption(c, t)
        return self.surface.makeImageSnapshot().toarray(colorType=sk.ColorType.kRGBA_8888_ColorType)

    def composite(self, frame, t):
        import numpy as np

        f = frame.astype(np.float32)
        layer = self.layer(t)
        a = layer[..., 3:4].astype(np.float32) * (1 / 255.0)
        out = f * (1 - a) + layer[..., :3].astype(np.float32)
        return np.clip(out, 0, 255).astype(np.uint8)


def _chunk(args):
    project, base, plan_path, size, f0, f1, out, crf, ffmpeg, fps = args
    import numpy as np

    project = pathlib.Path(project)
    W, H = map(int, size.split("x"))
    plan = json.loads(pathlib.Path(plan_path).read_text(encoding="utf-8"))
    timing = json.loads((project / "audio" / "timing.json").read_text(encoding="utf-8"))
    ov = Overlay(plan, timing, W, H, project)
    dec = subprocess.Popen([ffmpeg, "-v", "error", "-ss", f"{f0 / fps:.4f}", "-i", str(base), "-frames:v", str(f1 - f0),
                            "-vf", f"scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], stdout=subprocess.PIPE, **HIDE)
    enc = subprocess.Popen([ffmpeg, "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(fps),
                            "-i", "-", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-threads", "2",
                            "-pix_fmt", "yuv420p", str(out)], stdin=subprocess.PIPE, **HIDE)
    prog = pathlib.Path(str(out) + ".prog")
    n_bytes = W * H * 3
    last = None
    for n in range(f0, f1):
        buf = dec.stdout.read(n_bytes)
        if len(buf) < n_bytes:  # (the base can be a frame short at the very end: repeat the last frame)
            if last is None:
                break
            frame = last
        else:
            frame = np.frombuffer(buf, np.uint8).reshape(H, W, 3)
            last = frame
        enc.stdin.write(ov.composite(frame, n / fps).tobytes())
        if (n - f0) % 15 == 14:
            prog.write_text(str(n - f0 + 1))
    prog.write_text(str(f1 - f0))
    enc.stdin.close()
    if enc.wait() != 0:
        raise RuntimeError("ffmpeg failed for an overlay chunk")
    dec.kill()
    return f0, f1


def still(project: pathlib.Path, base: pathlib.Path, plan_path: pathlib.Path, size: str, t: float, out: pathlib.Path, ffmpeg: str):
    """One finished-looking frame (footage + overlay) for the draft review."""
    import numpy as np
    from PIL import Image

    W, H = map(int, size.split("x"))
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    timing = json.loads((project / "audio" / "timing.json").read_text(encoding="utf-8"))
    raw = subprocess.run([ffmpeg, "-v", "error", "-ss", f"{t:.3f}", "-i", str(base), "-frames:v", "1", "-vf", f"scale={W}:{H}",
                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, **HIDE).stdout
    frame = np.frombuffer(raw[: W * H * 3], np.uint8).reshape(H, W, 3) if len(raw) >= W * H * 3 else np.zeros((H, W, 3), np.uint8)
    Image.fromarray(Overlay(plan, timing, W, H, project).composite(frame, t)).save(out)


def render(project: pathlib.Path, base: pathlib.Path, plan_path: pathlib.Path, size: str, rsize: str, out: pathlib.Path,
           audio: pathlib.Path | None, ffmpeg: str, workers: int, crf: int = 23, fps: int = 30):
    import multiprocessing as mp

    timing = json.loads((project / "audio" / "timing.json").read_text(encoding="utf-8"))
    n = int(round(timing["total_duration"] * fps))
    k = max(1, min(workers, 4, n // 60 or 1))
    work = project / "out" / "chunks"
    work.mkdir(parents=True, exist_ok=True)
    for old in list(work.glob("*.mp4")) + list(work.glob("*.prog")):
        old.unlink()
    bounds = [n * i // k for i in range(k + 1)]
    jobs = [(str(project), str(base), str(plan_path), rsize, bounds[i], bounds[i + 1], str(work / f"o{i:03d}.mp4"), crf - 2,
             ffmpeg, fps) for i in range(k)]
    t0 = time.time()
    print(f"overlay: {n} frames at {rsize} on {k} workers", flush=True)
    with mp.get_context("spawn").Pool(k) as pool:
        for b0, b1 in pool.imap_unordered(_chunk, jobs):
            print(f"  frames {b0}-{b1} done ({time.time() - t0:.0f}s)", flush=True)
    lst = work / "list.txt"
    lst.write_text("".join(f"file '{pathlib.Path(j[6]).as_posix()}'\n" for j in jobs), encoding="utf-8")
    cmd = [ffmpeg, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst)]
    if audio:
        cmd += ["-i", str(audio), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "192k", "-shortest"]
    if rsize != size:
        w, h = size.split("x")
        cmd += ["-vf", f"scale={w}:{h}:flags=lanczos", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-c:v", "copy"]
    cmd += ["-movflags", "+faststart", str(out)]
    subprocess.run(cmd, check=True, **HIDE)
    print(f"wrote {out} ({n} frames in {time.time() - t0:.0f}s)", flush=True)


if __name__ == "__main__":
    sys.exit("run through film_render.py --footage")
