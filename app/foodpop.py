"""Food pop-out for thumbnails: the main thing in the picture (the dish, the pan, the hands making it) is cut out with
the free U2-Net salient-object model (runs on the CPU, no AI service, nothing paid) and laid over a blurred, darker
copy of the same picture, a little bigger, with a thin white edge, a warm glow and a soft shadow. Everything in the
thumbnail still comes from the clip's own frame: nothing is invented.

A cut-out is used only when it is clearly one thing: not too small, not most of the picture, one compact piece, and
not a texture that runs into the sides (a full pan of batter, a crowd). Otherwise None: the thumbnail is made
the normal way.

Account setting "thumb_pop" ("1" on, the default; "0" off). The model (~170 MB) is baked into the image by the
Dockerfile, or downloaded once onto the data volume; it is loaded for a cut-out and let go afterwards, so it does
not stay in memory between thumbnails.
"""
import logging
import os
import threading
from pathlib import Path

import numpy as np
from PIL import Image, ImageEnhance, ImageFilter

from .config import BASE_DATA_DIR

log = logging.getLogger(__name__)

MODEL_URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx"
_lock = threading.Lock()  # one cut-out at a time (and one copy of the model in memory)

# what counts as "one clear thing"
MIN_FRAC, MAX_FRAC = 0.06, 0.62  # share of the picture
MIN_SOLID = 0.35  # area of the piece / area of its box
SIDE_RUN = 0.40  # a piece touching a side along more than this share of it "runs into" that side


def on() -> bool:
    try:
        from .db import get_setting

        return (get_setting("thumb_pop") or "1") != "0"
    except Exception:  # noqa: BLE001  (no account context, e.g. a tool on the PC)
        return True


_failed_at = 0.0  # last failed download (time.time()): not tried again for an hour


def _model() -> Path:
    global _failed_at
    import time

    baked = Path(__file__).resolve().parent.parent / "models" / "u2net.onnx"  # put there by the Dockerfile
    if baked.exists():
        return baked
    p = BASE_DATA_DIR / "models" / "u2net.onnx"
    if not p.exists():  # one-time download onto the data volume
        if time.time() - _failed_at < 3600:
            raise RuntimeError("pop-out model not available (download failed recently)")
        import httpx

        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{os.getpid()}.part")
        try:
            with httpx.stream("GET", MODEL_URL, follow_redirects=True, timeout=120) as r:
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
            tmp.replace(p)
        except Exception:
            _failed_at = time.time()
            tmp.unlink(missing_ok=True)
            raise
    return p


def soft_mask(img: Image.Image) -> np.ndarray:
    """0..1 per pixel: how much it belongs to the main thing (U2-Net, 320x320, scaled back)."""
    import onnxruntime as ort

    with _lock:
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2  # leave the other cores to ffmpeg
        sess = ort.InferenceSession(str(_model()), so, providers=["CPUExecutionProvider"])
        try:
            x = np.asarray(img.convert("RGB").resize((320, 320), Image.LANCZOS)).astype(np.float32) / 255.0
            x = (x - np.array([0.485, 0.456, 0.406], np.float32)) / np.array([0.229, 0.224, 0.225], np.float32)
            out = sess.run(None, {sess.get_inputs()[0].name: x.transpose(2, 0, 1)[None].astype(np.float32)})[0][0, 0]
        finally:
            del sess  # let the ~170 MB go: thumbnails are few
    m = (out - out.min()) / (out.max() - out.min() + 1e-8)
    big = Image.fromarray((m * 255).astype(np.uint8)).resize(img.size, Image.LANCZOS)
    return np.asarray(big).astype(np.float32) / 255.0


def main_piece(m: np.ndarray) -> tuple[np.ndarray, dict] | None:
    """The main thing(s) of the mask if they are clear, else None. Returns (0/1 mask, facts). Every piece at least a
    quarter the size of the biggest is kept (a cook AND the dish in front of her: the dish is never left blurred)."""
    import cv2

    H, W = m.shape
    hard = (m > 0.5).astype(np.uint8)
    n, lab, stats, cent = cv2.connectedComponentsWithStats(hard, connectivity=8)
    if n <= 1:
        return None
    areas = stats[1:, cv2.CC_STAT_AREA]
    top = int(areas.max())
    keep = [1 + j for j, a in enumerate(areas) if a >= max(0.25 * top, 0.01 * W * H)]
    if not keep:
        return None  # only specks
    piece = np.isin(lab, keep)
    area = int(piece.sum())
    ys, xs = np.nonzero(piece)
    x, y, w, h = int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)
    i = 1 + int(np.argmax(areas))
    bw, bh = int(stats[i, cv2.CC_STAT_WIDTH]), int(stats[i, cv2.CC_STAT_HEIGHT])
    frac = area / float(W * H)
    solid = top / float(max(1, bw * bh))  # how compact the biggest piece is
    runs = 0
    for edge, length in ((piece[0, :], W), (piece[-1, :], W), (piece[:, 0], H), (piece[:, -1], H)):
        if edge.sum() > SIDE_RUN * length:
            runs += 1
    facts = {"frac": round(frac, 3), "solid": round(solid, 3), "runs": runs, "pieces": len(keep), "box": (x, y, w, h),
             "c": (float(xs.mean()), float(ys.mean()))}
    if not (MIN_FRAC <= frac <= MAX_FRAC) or solid < MIN_SOLID or runs >= 2:
        return None
    return piece.astype(np.uint8), facts


def pop(base: Image.Image, mask: np.ndarray | None = None) -> Image.Image | None:
    """The pop-out picture (same size, RGBA) or None when there is no clear thing to lift out."""
    W, H = base.size
    m = soft_mask(base) if mask is None else mask
    got = main_piece(m)
    if got is None:
        return None
    piece, facts = got
    # the soft edge of the model, only around the chosen piece (other blobs dropped)
    near = _grow(Image.fromarray(piece * 255), W * 0.02)
    soft = np.clip((m - 0.24) / 0.52, 0, 1) * (np.asarray(near) / 255.0)
    alpha = Image.fromarray((soft * 255).astype(np.uint8))

    # a little bigger, about the piece's centre, never bigger than the picture allows
    x, y, w, h = facts["box"]
    cx, cy = facts["c"]
    k = 1.10
    for _ in range(6):
        if (cx - (cx - x) * k >= 0 and cx + (x + w - cx) * k <= W and cy - (cy - y) * k >= 0 and cy + (y + h - cy) * k <= H):
            break
        k -= 0.02
    k = max(1.0, k)

    rgb = base.convert("RGB")
    fg = ImageEnhance.Sharpness(rgb).enhance(1.6)
    fg = ImageEnhance.Color(fg).enhance(1.25)
    fg = ImageEnhance.Contrast(fg).enhance(1.06)
    fgA = _scale(fg.convert("RGBA"), k, cx, cy)
    al = _scale(alpha, k, cx, cy)

    out = ImageEnhance.Brightness(rgb.filter(ImageFilter.GaussianBlur(max(4, W * 0.02)))).enhance(0.58).convert("RGBA")
    glow = _grow(al, W * 0.028).filter(ImageFilter.GaussianBlur(W * 0.03))
    out.alpha_composite(_solid((255, 205, 70), glow.point(lambda v: int(v * 0.75)), (W, H)))
    shadow = al.filter(ImageFilter.GaussianBlur(W * 0.02)).point(lambda v: int(v * 0.65))
    sh = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sh.paste(_solid((0, 0, 0), shadow, (W, H)), (int(W * 0.012), int(W * 0.022)))
    out.alpha_composite(sh)
    edge = _grow(al.point(lambda v: 255 if v > 110 else 0), W * 0.012).filter(ImageFilter.GaussianBlur(1.2))
    out.alpha_composite(_solid((255, 255, 255), edge, (W, H)))
    fgA.putalpha(al)
    out.alpha_composite(fgA)
    return out


def _grow(mask: Image.Image, size: float) -> Image.Image:
    """Grow a mask by about size/2 pixels (OpenCV dilate: milliseconds, unlike PIL's MaxFilter)."""
    import cv2

    k = _odd(size)
    return Image.fromarray(cv2.dilate(np.asarray(mask), cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k))))


def _odd(v: float) -> int:
    n = max(3, int(v))
    return n if n % 2 else n + 1


def _solid(rgb, alpha: Image.Image, size) -> Image.Image:
    layer = Image.new("RGBA", size, rgb + (0,))
    layer.putalpha(alpha)
    return layer


def _scale(im: Image.Image, k: float, cx: float, cy: float) -> Image.Image:
    if abs(k - 1.0) < 1e-3:
        return im.copy()
    W, H = im.size
    big = im.resize((max(1, int(W * k)), max(1, int(H * k))), Image.LANCZOS)
    out = Image.new(im.mode, (W, H), 0)
    out.paste(big, (-int(round(cx * k - cx)), -int(round(cy * k - cy))))
    return out
