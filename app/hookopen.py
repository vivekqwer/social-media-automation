"""Strong first second ("hook opening") for Shorts.

Viewers of the Shorts feed decide in the first second whether to stay. Before this, every Short opened with a still
picture of its thumbnail for 0.7 s. Now it opens with MOVEMENT:

  0.0 - 0.2 s   the thumbnail (a designed frame, so the Short's cover still looks like the thumbnail)
  0.2 - ~1.5 s  the clip's most exciting moment (the "teaser"), with a quick zoom-in and 2-4 big bold words
                (the thumbnail's words), the title band with the face stays where it always is
  last frame    a one-frame flash (no whoosh sound)
  then          the clip plays from its normal start, exactly as before (captions, reminder, credit unchanged)

Where the teaser comes from: inside the clip's own section, never its first 2 seconds. The "most replayed" heat of the
source video (Project.heatmap) when YouTube has it, mixed with loudness and movement measured on small pictures
(ffmpeg + numpy, no AI). Picture: from the clip's raw section (src/src_<s>_<e>.mp4, or my own uploaded file), laid out
exactly like the clip (render.build_filter) but without captions or reminder. Without the raw section: from body.mp4
(then its captions show in the teaser).

The teaser is made into hook.mp4 (kept, keyed by hook.json, so a new thumbnail does not make it again) and joined
in front of body.mp4 by render.apply_short_cover, which also lays the like & subscribe sticker over it, moved later by
the teaser's length. The video is at most TEASE_MAX seconds longer than the clip.

Switches: the Super Admin's "clips.hook_open" (on by default) and each clip's own (Clip.hook_on; empty = on).
Clip.hook_v says what the finished video carries (None = made before this existed, 0 = without, -1 = failed,
VERSION = has it); Clip.hook_len = seconds of opening in front of the clip (0 = none).

Clips still waiting to upload get it by themselves, one at a time, by the same re-make job as the sticker
(subscribe_anim.remake_tick): one "look" re-make for both.
"""
import json
import logging
import math
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

log = logging.getLogger(__name__)

VERSION = 1  # change when the look changes: waiting clips are then made again by themselves
PERM = "clips.hook_open"
MIN_CLIP = 8.0  # shorter clips get none
TEASE_MIN, TEASE_MAX = 1.2, 1.8
SKIP_HEAD = 2.0  # the teaser never shows the clip's own first 2 seconds (they play right after it) ...
HEAD_SHARE = 0.2  # ... nor its first fifth: a moment that comes back within seconds is no flash-forward
END_PAD = 0.4  # ... nor its very last moment
COVER = 0.2  # the thumbnail as the very first frames (YouTube takes the Short's cover from the video)
MAX_TOTAL = 180.0  # YouTube's longest Short
SHORT_60 = 60.0  # a clip of up to 60 s stays within 60 s with its opening (the classic Shorts length)
HOP = 0.1  # seconds per measuring step
POP_MS = 170  # the words pop in
SECONDS_EXTRA = 15  # about how much longer a re-make takes with the opening (measured +15-16 s on a 35 s Short, 4-core PC)


# ---------------------------------------------------------------- switches
def on() -> bool:
    """The Super Admin's switch for the account, and the copy's own off list (hooks.on: also the owner's own copy)."""
    try:
        from . import hooks

        return hooks.on(PERM)
    except Exception:  # noqa: BLE001
        return True


def wanted(clip) -> bool:
    """Should this clip open with the teaser (Shorts only; its own switch; the Super Admin's switch)?"""
    if getattr(clip, "hook_on", None) is False or getattr(clip, "aspect", None) != "9:16":
        return False
    if getattr(clip, "pc_item_id", None):
        return False  # a video from the PC folder goes up as it is
    kw = getattr(clip, "kw", None)
    if isinstance(kw, dict) and (kw.get("long") or kw.get("film")):
        return False  # a long video; a cinematic film opens with its own hook (app/films.py)
    return on()


def length_for(dur: float) -> float:
    """Teaser seconds for a clip of `dur` seconds (0 = none: too short, or the Short would get too long)."""
    dur = float(dur or 0)
    if dur < MIN_CLIP:
        return 0.0
    n = 1.5 if dur >= 14 else 1.3 if dur >= 10 else TEASE_MIN
    n = min(n, MAX_TOTAL - dur)
    if dur <= SHORT_60:
        n = min(n, SHORT_60 - dur)
    return round(n, 2) if n >= TEASE_MIN - 1e-6 else 0.0


def _dur(clip) -> float:
    return float((getattr(clip, "end", 0) or 0) - (getattr(clip, "start", 0) or 0))


def needs(clip) -> bool:
    """A waiting clip whose finished video does not open with the current teaser, and would if made now."""
    if getattr(clip, "youtube_id", None) or getattr(clip, "status", None) not in ("queued", "rendered"):
        return False
    v = getattr(clip, "hook_v", None)
    if v is not None and (v < 0 or v >= VERSION):
        return False  # has it, or it failed (the re-make button tries those again)
    return wanted(clip) and length_for(_dur(clip)) > 0


def shift(clip) -> float:
    """Seconds of opening in front of the clip in its finished video (out.mp4)."""
    try:
        v = getattr(clip, "hook_v", None)
        return float(getattr(clip, "hook_len", 0) or 0) if v is not None and v > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------- words
def words(clip, project) -> list:
    """2-4 big words: the thumbnail's words (typed by the owner, or the designer's pick from the title)."""
    from .thumbdesign import DEVA, hook_words, words_for

    try:
        ws, _own = words_for(clip, project)
    except Exception:  # noqa: BLE001
        ws = []
    if len(ws) > 4:
        best = hook_words(" ".join(ws))
        ws = [w if DEVA.search(w) else w.upper() for w in best] or ws[:4]
    return [w for w in ws if w.strip()][:4]


def text_events(ws: list, W: int, H: int, length: float, start: float = 0.0) -> list:
    """Subtitle events of the big words (libass: Hindi is shaped correctly), between the title band and YouTube's
    own text at the bottom, clear of its buttons on the right. They pop in at `start` and grow slowly."""
    from .config import FONTS_DIR
    from .render import _ass_time, ass_text
    from .thumbdesign import DEVA, key_index
    from .thumbs import _fit

    text = " ".join(ws).strip()
    if not text:
        return []
    hindi = bool(DEVA.search(text))
    fname, ffile = ("Noto Sans Devanagari", FONTS_DIR / "NotoSansDevanagari-Bold.ttf") if hindi else \
        ("Anton", FONTS_DIR / "Anton-Regular.ttf")
    size, lines, lh = _fit(text, ffile, W * 0.80, H * 0.25, 3, int(H * 0.098), int(H * 0.05))
    step = lh * 0.80 if hindi else size * 1.06  # tight lines (both fonts have a tall line box)
    key = key_index(ws)
    # the line holding the strongest word is yellow, the others white (like the thumbnail)
    pos, hl = 0, -1
    for i, ln in enumerate(lines):
        n = len(ln.split())
        if pos <= key < pos + n:
            hl = i
        pos += n
    if len(lines) == 1:
        hl = -1 if len(ws) > 1 else 0
    cx, cy = int(W * 0.5), H * 0.455
    y0 = cy - step * (len(lines) - 1) / 2
    bord, shad = max(6, size // 10), max(3, size // 22)
    t0, t1 = _ass_time(start), _ass_time(length + 0.05)
    grow = int(max(POP_MS + 10, (length - start) * 1000))
    out = []
    for i, ln in enumerate(lines):
        col = "00D7FF" if i == hl else "FFFFFF"
        out.append(f"Dialogue: 6,{t0},{t1},Default,,0,0,0,,{{\\an5\\pos({cx},{int(y0 + i * step)})\\fn{fname}\\fs{lh}"
                   f"\\b{1 if hindi else 0}\\bord{bord}\\shad{shad}\\3c&H000000&\\4c&H000000&\\4a&H50&\\c&H{col}&"
                   f"\\fscx145\\fscy145\\t(0,{POP_MS},\\fscx100\\fscy100)\\t({POP_MS},{grow},\\fscx107\\fscy107)}}"
                   f"{ass_text(ln)}")
    return out


# ---------------------------------------------------------------- the moment
def _ff(args, timeout: float = 90):
    from .config import ffmpeg_bin

    try:
        return subprocess.run([ffmpeg_bin(), *args], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, -9, b"", b"timeout")


def _norm(x):
    import numpy as np

    x = np.asarray(x, np.float32)
    if x.size == 0:
        return x
    lo, hi = np.percentile(x, 10), np.percentile(x, 95)
    return np.clip((x - lo) / (hi - lo + 1e-6), 0, 1) if hi - lo > 1e-6 else np.zeros_like(x)


def loudness(src: Path, lead: float, dur: float):
    """Loudness (dB) per HOP seconds of [lead, lead + dur] of the file; None = no sound."""
    import numpy as np

    sr = 8000
    r = _ff(["-v", "error", "-ss", f"{lead:.2f}", "-t", f"{dur:.2f}", "-i", str(src), "-map", "0:a:0", "-ac", "1",
             "-ar", str(sr), "-f", "s16le", "-"], 60)
    if r.returncode != 0 or len(r.stdout) < sr:
        return None
    a = np.frombuffer(r.stdout[: len(r.stdout) // 2 * 2], np.int16).astype(np.float32)
    hop = int(sr * HOP)
    n = len(a) // hop
    if n < 2:
        return None
    rms = np.sqrt((a[: n * hop].reshape(n, hop) ** 2).mean(axis=1))
    return 20 * np.log10(rms + 1.0)


def motion(src: Path, lead: float, dur: float):
    """How much the picture changes per HOP seconds (small grey pictures, one cheap decoding pass); None = unreadable."""
    import numpy as np

    w, h = 48, 64
    r = _ff(["-v", "error", "-skip_loop_filter:v", "all", "-flags2:v", "fast", "-ss", f"{lead:.2f}", "-t", f"{dur:.2f}",
             "-i", str(src), "-map", "0:v:0", "-vf", f"fps={1 / HOP:.0f},scale={w}:{h}:flags=area,format=gray",
             "-f", "rawvideo", "-pix_fmt", "gray", "-"], 90)
    n = len(r.stdout) // (w * h)
    if n < 3:
        return None
    fr = np.frombuffer(r.stdout[: n * w * h], np.uint8).reshape(n, h, w).astype(np.float32)
    d = np.abs(fr[1:] - fr[:-1]).mean(axis=(1, 2))
    return np.concatenate([[d[0]], d])


def heat_curve(project, start: float, n: int):
    """The "most replayed" heat of the source video for n steps from `start` (seconds of the source), None = none."""
    import numpy as np

    segs = getattr(project, "heatmap", None) or []
    if not segs or getattr(project, "mode", None) == "original":
        return None
    out = np.zeros(n, np.float32)
    seen = False
    for i in range(n):
        t = start + (i + 0.5) * HOP
        for sg in segs:
            try:
                if float(sg["start_time"]) <= t < float(sg["end_time"]):
                    out[i] = float(sg.get("value") or 0)
                    seen = True
                    break
            except (KeyError, TypeError, ValueError):
                continue
    if not seen or float(out.max() - out.min()) < 0.03:
        return None  # flat over this clip: says nothing about which second is best
    return out


def pick(dur: float, length: float, loud=None, move=None, heat=None, avoid=()) -> dict:
    """Where the teaser starts (seconds of the clip). Pure: the curves are per HOP seconds of the clip.
    Never in the first SKIP_HEAD seconds (nor the first HEAD_SHARE of a long clip), never past dur - END_PAD, never
    inside `avoid` [(start, end)]."""
    import numpy as np

    hi = dur - length - END_PAD
    lo = max(SKIP_HEAD, min(dur * HEAD_SHARE, hi))
    if hi < lo:  # cannot happen for clips of MIN_CLIP or more; kept safe
        return {"t": round(max(0.0, min(lo, dur - length)), 2), "by": "fixed"}
    n = int(math.ceil(dur / HOP))
    parts, by = [], []
    for curve, w, name in ((loud, 0.55, "loud"), (move, 0.45, "motion")):
        if curve is not None and len(curve) >= 3:
            c = np.zeros(n, np.float32)
            k = min(n, len(curve))
            c[:k] = _norm(curve)[:k]
            parts.append((c, w))
            by.append(name)
    score = sum(c * w for c, w in parts) / max(1e-6, sum(w for _c, w in parts)) if parts else np.zeros(n, np.float32)
    if heat is not None and len(heat) >= 3:
        hc = np.zeros(n, np.float32)
        k = min(n, len(heat))
        hc[:k] = _norm(heat)[:k]
        score = 0.5 * hc + 0.5 * score if parts else hc
        by.insert(0, "heat")
    m = max(1, int(round(length / HOP)))
    best, best_s = None, -1.0
    k = int(math.ceil(lo / HOP - 1e-6))
    while k * HOP <= hi + 1e-6:
        t = k * HOP
        if not any(t < b and t + length > a for a, b in avoid):
            s = float(score[k:k + m].mean()) if k + m <= len(score) else -1.0
            if s > best_s + 1e-6:
                best, best_s = t, s
        k += 1
    if best is None or not by:
        best = min(max(lo, dur * 0.55 - length / 2), hi)
        if any(best < b and best + length > a for a, b in avoid):
            best = lo
        return {"t": round(best, 2), "by": "middle"}
    return {"t": round(best, 2), "by": "+".join(by), "score": round(best_s, 3)}


# ---------------------------------------------------------------- the teaser video
def source(clip, project) -> tuple:
    """(file, lead seconds to the clip's start in it, raw?) for the teaser: the raw section (or my own uploaded file),
    else body.mp4 (raw = False: it already carries the band, captions and reminder). (None, 0, False) = nothing."""
    from .config import DATA_DIR
    from .render import own_source

    d = DATA_DIR / "clips" / str(clip.id)
    start = float(getattr(clip, "start", 0) or 0)
    if project is not None and getattr(project, "mode", None) == "original":
        src, lead = own_source(clip.id), start
    else:
        src, lead = d / "src" / f"src_{int(start)}_{int(float(getattr(clip, 'end', 0) or 0)) + 1}.mp4", start - int(start)
    if src is not None and Path(src).exists():
        return Path(src), lead, True
    if (d / "body.mp4").exists():
        return d / "body.mp4", 0.0, False
    return None, 0.0, False


def fps_of(path: Path) -> float:
    from .config import ffmpeg_bin

    try:
        r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=30)
        m = re.search(r"Video:.*?([\d.]+) fps", r.stderr or "")
        f = float(m.group(1)) if m else 0.0
    except Exception:  # noqa: BLE001
        f = 0.0
    return f if 10 <= f <= 120 else 30.0


def _punch(W: int, H: int, fps: float, start: float, length: float) -> str:
    """Quick zoom-in (to 110 % in 0.25 s from `start`), then a slow creep: the picture moves at once."""
    f0, n = int(round(start * fps)), max(1, int(round(0.25 * fps)))
    creep = 0.035 / max(1.0, (length - start) * fps)
    z = (f"1+0.10*(1-pow(1-min(max(on-{f0},0)/{n},1),3))+{creep:.6f}*max(on-{f0},0)")
    return (f"zoompan=z='{z}':x='(iw-iw/zoom)/2':y='(ih-ih/zoom)/2':d=1:s={W}x{H}:fps={fps:.3f}")


def _flash(fps: float, length: float) -> str:
    """The last frame of the teaser, brighter: the one-frame flash into the clip."""
    t = max(0.0, length - 1.0 / fps - 0.001)
    return f"eq=brightness=0.32:saturation=0.8:enable='gte(t,{t:.3f})'"


def _project(clip):
    from .db import Project, SessionLocal

    if not getattr(clip, "project_id", None):
        return None
    try:
        with SessionLocal() as s:
            p = s.get(Project, clip.project_id)
            if p is not None:
                s.expunge(p)
            return p
    except Exception:  # noqa: BLE001
        return None


def plan(clip, project, src: Path, lead: float, raw: bool, length: float, W: int, H: int) -> dict:
    """Where the teaser starts (heat + loudness + movement of the clip's own section)."""
    dur = _dur(clip)
    avoid = []
    if not raw:  # body.mp4 carries the reminder pill near the end: the teaser stays clear of it
        try:
            from .reminder import plan as rplan

            cta = rplan(clip, W, H, dur)
            if cta:
                avoid.append((float(cta["start"]) - 0.3, float(cta["end"]) + 0.3))
        except Exception:  # noqa: BLE001
            pass
    try:
        loud = loudness(src, lead, dur)
    except Exception:  # noqa: BLE001
        loud = None
    try:
        move = motion(src, lead, dur)
    except Exception:  # noqa: BLE001
        move = None
    heat = heat_curve(project, float(getattr(clip, "start", 0) or 0), int(math.ceil(dur / HOP)))
    return pick(dur, length, loud, move, heat, avoid)


def prepare(clip, body: Path) -> dict | None:
    """render.apply_short_cover: the teaser for this clip, made (or taken from the last time) as hook.mp4 next to
    body.mp4. None = no teaser: clip.hook_v / hook_len are then set (0 = not on this clip, -1 = it failed).
    Never raises."""
    try:
        if not wanted(clip):
            clip.hook_v, clip.hook_len = 0, 0.0
            return None
        length = length_for(_dur(clip))
        if not length:
            clip.hook_v, clip.hook_len = 0, 0.0
            return None
        return build(clip, _project(clip), Path(body))
    except Exception as e:  # noqa: BLE001  (an extra: the Short is then made as before)
        from .render import _note

        _note("Making the strong first second of a Short", e)
        try:
            clip.hook_v, clip.hook_len = -1, 0.0
        except Exception:  # noqa: BLE001
            pass
        return None



def _face_sig(clip) -> list:
    """Which photo the title band would carry now (none after "My photo: Off"): a cached teaser with another one is
    made again."""
    try:
        from .faces import face_for

        fp = face_for(getattr(clip, "destination_id", None)) if getattr(clip, "thumb_face", None) is not False else None
        return [fp.name, int(fp.stat().st_mtime)] if fp else []
    except Exception:  # noqa: BLE001
        return []

def build(clip, project, body: Path) -> dict:
    """Make hook.mp4 (or re-use it when nothing it depends on changed). Raises when it cannot be made."""
    from .render import DIMS, _esc, _has_audio, _subject, build_ass, build_filter, layout
    from .config import FONTS_DIR, ffmpeg_bin
    from .ingest import video_size

    workdir = body.parent
    length = length_for(_dur(clip))
    W, H = video_size(body) or DIMS["9:16"]
    fps = fps_of(body)
    src, lead, raw = source(clip, project)
    if src is None:
        raise RuntimeError("no video file to take the opening from")
    thumb = Path(getattr(clip, "thumb_path", None) or "")
    cover = COVER if getattr(clip, "short_cover", None) is not False and getattr(clip, "thumb_path", None) and thumb.exists() else 0.0
    ws = words(clip, project)
    try:
        st = src.stat()
        sig = [src.name, st.st_size, int(st.st_mtime)]
    except OSError:
        sig = [src.name]
    banner_in = [getattr(clip, "title", None), getattr(clip, "frame_title", None), getattr(clip, "thumb_face", None),
                 getattr(clip, "credit_on", None), getattr(project, "channel", None), getattr(clip, "destination_id", None),
                 getattr(clip, "fit", None), getattr(clip, "reframe", None), sorted(getattr(clip, "effects", None) or []),
                 _face_sig(clip)]
    vol = max(0.0, min(3.0, float(getattr(clip, "orig_volume", None) if getattr(clip, "orig_volume", None) is not None else 1.0)))
    mpath = None
    try:  # the clip's background track (app/music.py): the teaser plays its first seconds, the body goes on from there
        from .music import path_of

        mpath = path_of(getattr(clip, "music", None))
    except Exception:  # noqa: BLE001
        mpath = None
    base_key = [VERSION, sig, raw, round(lead, 2), round(_dur(clip), 2), length, W, H, round(fps, 3), ws, cover, banner_in,
                round(vol, 2)] + ([getattr(clip, "music", None)] if mpath else [])
    meta_p, out = workdir / "hook.json", workdir / "hook.mp4"
    try:
        old = json.loads(meta_p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        old = {}
    if old.get("key") == base_key and out.exists() and out.stat().st_size > 1000:
        return {"path": str(out), "len": float(old["len"]), "cover": float(old.get("cover", 0)), "t": old.get("t"), "cached": True}
    pk = plan(clip, project, src, lead, raw, length, W, H)
    t = float(pk["t"])
    events = text_events(ws, W, H, length, cover)
    punch = _punch(W, H, fps, cover, length)
    flash = _flash(fps, length)
    has_audio = _has_audio(src)
    fade = f"afade=t=in:d=0.03,afade=t=out:st={max(0.0, length - 0.06):.2f}:d=0.06"
    cmd = [ffmpeg_bin(), "-y", "-ss", f"{lead + t:.2f}", "-f", "mov", "-i", str(src)]
    if raw:
        size = video_size(src)
        banner = None
        if getattr(clip, "frame_title", None) is not False:
            try:
                from .branding import make_banner

                banner = make_banner(clip, project, W, H, workdir)
            except Exception:  # noqa: BLE001  (the band is an extra here too)
                banner = None
        if banner:
            banner["idx"] = 1
            cmd += ["-loop", "1", "-i", banner["path"]]
        mus = None
        if mpath:
            mus = (2 if banner else 1, 0.0, False)
            cmd += ["-stream_loop", "-1", "-i", str(mpath)]
        look = SimpleNamespace(aspect=clip.aspect, fit=getattr(clip, "fit", None), reframe=getattr(clip, "reframe", None),
                               effects=[e for e in (getattr(clip, "effects", None) or []) if e == "bw"], overlays=[],
                               caption_style={}, captions=[], orig_volume=vol, voice_offset=0, voice_fit=None)
        credit = f"Credit: {project.channel}" if project is not None and getattr(clip, "credit_on", None) is not False \
            and getattr(project, "channel", None) else ""
        subj = _subject(clip, src, project, layout(clip, W, H, size)) if project is not None else None
        fc = build_filter(look, W, H, length, workdir, False, has_audio, credit, subj, size, 0.0, banner, None,
                          ass_name="hook.ass", extra_ass=events, punch=punch, music=mus)
        if not fc.endswith("[a0]anull[a]") or "[v];" not in fc:
            raise RuntimeError("unexpected filter layout")
        fc = fc[: -len("[a0]anull[a]")] + f"[a0]{fade}[a]"
        fc = fc.replace("[v];", f"[vh];[vh]{flash}[v];", 1)
    else:  # body.mp4: band, credit (and captions) are already in the picture
        build_ass([], {}, W, H, workdir / "hook.ass", extra=events)
        same = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
        if mpath:
            from .music import chain as music_chain

            cmd += ["-stream_loop", "-1", "-i", str(mpath)]
            audio = music_chain(1, 0.0, length, False) + f",{fade}[a]"
        elif has_audio:
            audio = f"[0:a]volume=1,{same},apad,{fade}[a]"
        else:
            audio = f"anullsrc=r=44100:cl=stereo,atrim=duration={length:.2f}[a]"
        fc = f"[0:v]setsar=1,{punch},ass=hook.ass:fontsdir='{_esc(FONTS_DIR)}',{flash}[v];" + audio
    cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-r", f"{fps:.3f}", "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            "-t", f"{length:.2f}", "hook.tmp.mp4"]
    r = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, timeout=300)
    tmp = workdir / "hook.tmp.mp4"
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise RuntimeError("ffmpeg (opening): " + (r.stderr or "")[-400:])
    tmp.replace(out)
    meta_p.write_text(json.dumps({"key": base_key, "len": length, "cover": cover, "t": t, "by": pk.get("by"), "raw": raw}),
                      encoding="utf-8")
    return {"path": str(out), "len": length, "cover": cover, "t": t, "by": pk.get("by"), "cached": False}


# ---------------------------------------------------------------- the dashboard
def status() -> dict:
    """For the My channels card: on, and the waiting clips still to get it (shared re-make job)."""
    from . import subscribe_anim

    on_ = on()
    out = {"on": on_, "version": VERSION, "seconds": TEASE_MAX, "waiting": 0}
    if not on_:
        return out
    try:
        rows = subscribe_anim.waiting()
        out["waiting"] = sum(1 for c in rows if needs(c))
        out["remake"] = subscribe_anim.status()
    except Exception:  # noqa: BLE001
        pass
    return out


def _sample_frame() -> bytes | None:
    """A frame from the newest finished Short of this account that opens with the teaser (words on screen)."""
    from .config import DATA_DIR
    from .db import Clip, SessionLocal

    with SessionLocal() as s:
        rows = (s.query(Clip).filter(Clip.hook_v == VERSION, Clip.output_path.isnot(None))
                .order_by(Clip.id.desc()).limit(8).all())
        for c in rows:
            p = Path(c.output_path)
            if not p.exists():
                continue
            cache = DATA_DIR / "clips" / str(c.id) / "hook_preview.jpg"
            if cache.exists() and cache.stat().st_mtime >= p.stat().st_mtime:
                return cache.read_bytes()
            at = min(float(c.hook_len or 1.0) - 0.15, COVER + 0.6)
            r = _ff(["-v", "error", "-ss", f"{max(0.0, at):.2f}", "-i", str(p), "-frames:v", "1", "-vf", "scale=360:-2",
                     "-q:v", "4", "-y", str(cache)], 30)
            if r.returncode == 0 and cache.exists():
                return cache.read_bytes()
    return None


def preview() -> bytes:
    """The card's picture: a real frame when there is one, else a drawn example (no video, no AI)."""
    try:
        b = _sample_frame()
        if b:
            return b
    except Exception:  # noqa: BLE001
        pass
    import io

    from PIL import Image, ImageDraw, ImageFont

    from .config import FONTS_DIR

    W, H = 360, 640
    img = Image.new("RGB", (W, H), (40, 30, 24))
    d = ImageDraw.Draw(img)
    for y in range(H):  # warm street-food colours
        k = y / H
        d.line([(0, y), (W, y)], fill=(int(120 + 90 * k), int(60 + 40 * k), int(20 + 10 * k)))
    d.ellipse((60, 330, 300, 560), fill=(230, 160, 40))
    d.ellipse((95, 360, 265, 520), fill=(250, 200, 80))
    d.rectangle((0, 54, W, 176), fill=(0, 0, 0))
    d.ellipse((16, 78, 86, 148), fill=(255, 255, 255))
    try:
        fb = ImageFont.truetype(str(FONTS_DIR / "Anton-Regular.ttf"), 30)
        big = ImageFont.truetype(str(FONTS_DIR / "Anton-Regular.ttf"), 64)
    except OSError:
        fb = big = ImageFont.load_default()
    d.text((100, 90), "TITLE OF THE SHORT", font=fb, fill=(255, 255, 255))
    for i, (w, col) in enumerate((("WAIT FOR", (255, 255, 255)), ("THIS!", (255, 215, 0)))):
        tw = d.textlength(w, font=big)
        d.text(((W - tw) / 2, 230 + i * 70), w, font=big, fill=col, stroke_width=5, stroke_fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def router():
    from fastapi import APIRouter, HTTPException
    from fastapi.responses import Response

    r = APIRouter()

    @r.get("/api/hook-open")
    def hook_open_get():
        return status()

    @r.get("/api/hook-open/preview.jpg")
    def hook_open_preview():
        return Response(preview(), media_type="image/jpeg", headers={"Cache-Control": "max-age=600"})

    @r.post("/api/hook-open/remake")
    def hook_open_remake():
        from . import acl, subscribe_anim

        acl.need("clips.rerender")  # the address needs the opening's switch; making clips again needs this one
        if not on():
            raise HTTPException(409, "The strong first second is switched off for this account.")
        return {**status(), **{"remake": subscribe_anim.restart()}}

    return r
