"""Background music for Shorts in which nobody speaks (the owner's choice, 2026-12-11).

Four tracks by Kevin MacLeod (incompetech.com), Creative Commons By Attribution 4.0: free to use on YouTube,
Instagram, Facebook and Threads as long as the credit is in the text. The files are in music/ (see CREDITS.txt).

A Short gets music when the caption track of its source says nobody talks in that part (or it has only a few words).
Then the video's own sound is left out and one of the four tracks plays under the whole clip (the same track every
time for the same clip). A clip with talking, with a voice-over, or of which we cannot tell keeps its own sound.
The credit goes into the YouTube description, the Instagram / Facebook text and the Threads post.

Switch: the setting "music_on" (My channels -> Background music). On by default only in the owner's own copy."""
import re
from pathlib import Path

from .db import Clip, Project, get_setting, set_setting

MUSIC_DIR = Path(__file__).resolve().parent.parent / "music"
TRACKS = [
    {"key": "happy_alley", "title": "Happy Alley"},
    {"key": "chipper_doodle_v2", "title": "Chipper Doodle v2"},
    {"key": "paradise_found", "title": "Paradise Found"},
    {"key": "monkeys_spinning_monkeys", "title": "Monkeys Spinning Monkeys"},
]
BY_KEY = {t["key"]: t for t in TRACKS}
MODES = ("cc", "own", "original")  # films and long videos have their own sound
VOLUME = 0.6  # the tracks are mastered loud: about -4 dB under them
FADE_OUT = 1.0
MAX_WORDS = 2  # this many caption words or fewer in the clip = nobody speaks
MIN_RATE = 0.08  # ... or fewer than this many words a second (auto-captions sometimes guess a word in street noise)
MAX_TRIES = 2  # a waiting clip whose music re-make did not work is left as it is after this many tries
CREDIT_RE = re.compile(r"\n*Music: \"[^\"\n]+\" Kevin MacLeod \(incompetech\.com\)\n"
                       r"Licensed under Creative Commons: By Attribution 4\.0 License\n"
                       r"http://creativecommons\.org/licenses/by/4\.0/")
DESC_MAX = 4900


def on() -> bool:
    v = get_setting("music_on")
    if v in ("0", "1"):
        return v == "1"
    try:
        from . import tenant

        return tenant.current() == tenant.OWNER
    except Exception:  # noqa: BLE001
        return False


def set_on(value: bool) -> dict:
    set_setting("music_on", "1" if value else "0")
    return status()


def path_of(key: str | None) -> Path | None:
    if not key or key not in BY_KEY:
        return None
    p = MUSIC_DIR / f"{key}.mp3"
    return p if p.exists() else None


def _clip_words(c: Clip, p: Project | None) -> int | None:
    """Caption words inside the clip; None = no caption information at all (we cannot tell)."""
    if p is not None and p.caption_track:
        from .quality import _words_in

        return _words_in(p.caption_track, float(c.start or 0), float(c.end or 0))[1]
    caps = [str(x.get("t", "")) for x in (c.captions or []) if isinstance(x, dict)]
    if caps:
        return len(" ".join(caps).split())
    return None


def speaks(c: Clip, p: Project | None) -> bool | None:
    """True = someone talks in the clip, False = nobody does, None = we cannot tell (no captions)."""
    if c.voice_path:
        return True  # a voice-over: that is talking
    words = _clip_words(c, p)
    if words is None:
        return None
    dur = max(1.0, float((c.end or 0) - (c.start or 0)))
    return not (words <= MAX_WORDS or words / dur < MIN_RATE)


def applies(c: Clip, p: Project | None) -> bool:
    if c.aspect != "9:16" or p is None or p.mode not in MODES or c.pc_item_id:
        return False
    kw = c.kw if isinstance(c.kw, dict) else {}
    return not (kw.get("long") or kw.get("film"))


def pick(c: Clip, p: Project | None) -> str | None:
    """The track this clip gets when it is made now (key), or None = it keeps its own sound."""
    try:
        if not on() or not applies(c, p) or speaks(c, p) is not False:
            return None
        avail = [t["key"] for t in TRACKS if path_of(t["key"])]
        return avail[int(c.id or 0) % len(avail)] if avail else None
    except Exception:  # noqa: BLE001  (music is an extra: never a reason to stop a clip)
        return None


def needs(c: Clip) -> bool:
    """A waiting clip whose finished video does not have the music it would get now (or has music it should not):
    subscribe_anim's re-make job makes it again (full render)."""
    if c.youtube_id or c.pc_item_id or c.status not in ("queued", "rendered"):
        return False
    if c.aspect != "9:16" and not getattr(c, "music", None):
        return False  # cheap: never gets music
    if tries().get(str(c.id), 0) >= MAX_TRIES:
        return False  # tried and it did not work (source gone...): it keeps the video it has
    from .db import SessionLocal

    with SessionLocal() as s:
        p = s.get(Project, c.project_id)
        return (pick(c, p) or None) != (getattr(c, "music", None) or None)


def tries() -> dict:
    import json

    try:
        return json.loads(get_setting("music_tries") or "{}") or {}
    except ValueError:
        return {}


def count_try(cid: int):
    """subscribe_anim's re-make starts a full render for the music of this clip."""
    import json

    t = tries()
    t[str(cid)] = int(t.get(str(cid), 0)) + 1
    if len(t) > 2000:
        t = dict(list(t.items())[-1000:])
    set_setting("music_tries", json.dumps(t))


def clear_tries():
    set_setting("music_tries", "{}")


def teaser_len(c) -> float:
    """Seconds of the opening teaser (app/hookopen.py) that will be in front of this clip: the body's music starts
    that far into the track, so the song runs on without a jump after the teaser."""
    try:
        from . import hookopen

        return hookopen.length_for(hookopen._dur(c)) if hookopen.wanted(c) else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def chain(idx: int, offset: float, dur: float, fade_out: bool = True) -> str:
    """Filter for input `idx` (the track, looped with -stream_loop -1): from `offset` seconds, `dur` long, quieter,
    in the format the rest of the mix uses. No output label."""
    same = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
    f = f"[{idx}:a]atrim=start={offset:.2f},asetpts=PTS-STARTPTS,{same},volume={VOLUME}"
    if fade_out and dur > FADE_OUT + 0.5:
        f += f",afade=t=out:st={dur - FADE_OUT:.2f}:d={FADE_OUT}"
    return f


def credit(key: str | None) -> str:
    t = BY_KEY.get(key or "")
    if not t:
        return ""
    return (f"Music: \"{t['title']}\" Kevin MacLeod (incompetech.com)\n"
            "Licensed under Creative Commons: By Attribution 4.0 License\n"
            "http://creativecommons.org/licenses/by/4.0/")


def short_credit(key: str | None) -> str:
    t = BY_KEY.get(key or "")
    return f"Music: \"{t['title']}\" by Kevin MacLeod (incompetech.com), CC BY 4.0" if t else ""


def with_credit(desc: str | None, key: str | None) -> str:
    """The description with exactly the music credit this clip's video has (none when it has no music). Placed before
    the original description of the source, so a long description never cuts it off."""
    d = desc or ""
    mark = "\n\n--- Original description ---"
    head, tail = d.split(mark, 1) if mark in d else (d, None)
    head = CREDIT_RE.sub("", head)  # only our own part: a credit in the source creator's description stays
    block = credit(key)
    if block:
        room = DESC_MAX - _bytes(block) - 2  # YouTube counts the description in bytes (Hindi = 3 bytes a letter)
        head = _cut(head.rstrip(), room)
        head = head + ("\n\n" if head.strip() else "") + block
    if tail is None:
        return _cut(head, DESC_MAX).rstrip() if block else head
    return _cut(head + mark + tail, DESC_MAX).rstrip()


def _bytes(s: str) -> int:
    return len(s.encode())


def _cut(s: str, n: int) -> str:
    return s.encode()[:max(0, n)].decode(errors="ignore")


def status() -> dict:
    return {"on": on(), "tracks": [{**t, "credit": short_credit(t["key"]), "ready": bool(path_of(t["key"]))}
                                   for t in TRACKS]}
