"""Is the finished dish on screen? A free, local judgement for the story films (no paid tools, no generated images).

How: the helper takes up to 6 free-licence Wikimedia Commons photos whose TITLE names the dish (nearly always the
finished dish: a plate of samosas, a bowl of biryani) as the reference look. From them it takes the dish's signature
colours: the saturated hue x saturation bins that hold 80% of the references' saturated pixels (golden-brown for a
fried samosa, red-orange for a curry). Every sampled frame of the footage is scored by how much of the middle of the
frame is in those colours, compared with the references (1.0 = as much as in the photos). Flour, dough, a white board
or a grey street have almost none of them, so preparation scores low.

Measured on the samosa source (27 min, a frame every 2 s): the finished / frying samosas (1330-1555 s) score a median
1.0; everything else a median 0.17, but 5% of the other frames reach 0.86 or more (golden ghee poured into flour, fried
masala filling, raw samosa shells under warm light). So: a frame counts as "dish" only at >= 0.85, "other" below 0.5,
"unsure" between (unsure = NOT the dish); a stretch counts only after 3 dish frames in a row (6 s); and stretches are
ranked by length x score, so the long real dish stretches win over short golden look-alikes. When the real dish is rare
in the source, a look-alike can still be picked: this sees colours, not objects. A pale finished dish (momos, idli)
has few saturated signature colours, so it is often "unsure" -> treated as not enough footage, never guessed. Without
reference photos nothing is called the dish.

Not used, and why: the helper's local language model (qwen2.5:3b) is text-only and cannot look at a frame; a clip's
captions and titles say what is talked about, not what is on screen.
"""
import numpy as np

HB, SBN = 18, 5  # 18 hue bins (20 degrees) x 5 saturation bins
SAT_FROM = 2  # signature bins are saturated: S >= 0.4
DARK_V = 0.2
DISH_AT, OTHER_BELOW = 0.85, 0.5
MIN_RUN = 3  # dish frames in a row before a stretch counts


def _hsv(rgb: np.ndarray):
    a = rgb.astype(np.float32) / 255.0
    mx, mn = a.max(axis=-1), a.min(axis=-1)
    d = mx - mn
    s = np.where(mx > 1e-6, d / np.maximum(mx, 1e-6), 0.0)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    dd = np.maximum(d, 1e-6)
    h = np.where(mx == r, ((g - b) / dd) % 6, np.where(mx == g, (b - r) / dd + 2, (r - g) / dd + 4)) / 6.0
    return np.where(d > 1e-6, h, 0.0), s, mx


def centre(rgb: np.ndarray, keep: float = 0.7) -> np.ndarray:
    """The middle of the frame: what stays large on screen after the 9:16 crop."""
    h, w = rgb.shape[:2]
    dy, dx = int(h * (1 - keep) / 2), int(w * (1 - keep) / 2)
    return rgb[dy:h - dy or h, dx:w - dx or w]


def hist(rgb: np.ndarray) -> np.ndarray:
    """Share of the middle's pixels in each hue x saturation bin (dark pixels, e.g. black bars, count in no bin)."""
    h, s, v = _hsv(centre(rgb))
    keep = v >= DARK_V
    hb = np.minimum((h * HB).astype(int), HB - 1)
    sb = np.minimum((s * SBN).astype(int), SBN - 1)
    out = np.zeros(HB * SBN, np.float64)
    np.add.at(out, (hb * SBN + sb)[keep], 1)
    return out / max(1, keep.size)


def profile(refs: list) -> dict | None:
    """The dish's signature colours from its reference photos (RGB arrays). None without usable references."""
    hs = [hist(r) for r in refs if r is not None and getattr(r, "size", 0)]
    if not hs:
        return None
    mean = np.mean(hs, axis=0)
    sat = np.array([(i % SBN) >= SAT_FROM for i in range(HB * SBN)])
    m = mean * sat
    tot = float(m.sum())
    if tot < 0.03:  # the references have almost no saturated colour (a pale dish): nothing can be judged
        return None
    order = np.argsort(-m)
    cum = np.cumsum(m[order])
    sig = np.zeros(HB * SBN, bool)
    sig[order[: int(np.searchsorted(cum, 0.8 * tot)) + 1]] = True
    return {"sig": sig, "ref": float(mean[sig].sum()), "n": len(hs)}


def score(rgb: np.ndarray, prof: dict | None) -> float:
    """0..1: the frame's share of the dish's signature colours, against the reference photos (0 = no references)."""
    if not prof:
        return 0.0
    return min(1.0, float(hist(rgb)[prof["sig"]].sum()) / max(1e-6, prof["ref"]))


def label(s: float) -> str:
    return "dish" if s >= DISH_AT else "other" if s < OTHER_BELOW else "unsure"


def runs(scores: list[float], step: float, min_run: int = MIN_RUN) -> list[dict]:
    """Stretches where the dish is on screen: >= min_run dish frames in a row (one unsure frame between two dish frames
    is bridged). scores: one per sampled frame, step seconds apart -> [{"start", "end", "score"}] in seconds, ranked by
    length x mean score (the long real stretches before short look-alikes)."""
    lab = [label(s) for s in scores]
    out, i, n = [], 0, len(lab)
    while i < n:
        if lab[i] != "dish":
            i += 1
            continue
        j = i
        while j + 1 < n and (lab[j + 1] == "dish" or (lab[j + 1] == "unsure" and j + 2 < n and lab[j + 2] == "dish")):
            j += 1
        if j - i + 1 >= min_run:
            out.append({"start": round(i * step, 2), "end": round((j + 1) * step, 2),
                        "score": round(float(np.mean(scores[i:j + 1])), 3)})
        i = j + 1
    return sorted(out, key=lambda r: -((r["end"] - r["start"]) * r["score"]))
