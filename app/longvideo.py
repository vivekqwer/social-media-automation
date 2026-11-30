"""Long videos: an automatic weekly compilation (16:9, 8-12 min) of the channel's own best clips.

No AI of any kind: the clips are picked by numbers the app already has, the pictures are drawn with Pillow and the
video is made with ffmpeg in small steps (one encode per segment into an intermediate file, then joined without
encoding again and the sound encoded once) so a small server never needs much memory.

* What goes in: clips already made for the channel (queued or on YouTube), on topic (niche_guard.why_off), licensed for
  reuse (mode cc with a CC licence, or permission with its note — each creator's credit kept), creator not on the
  never-use list (strikes.is_blocked), not rejected by the quality check, not removed / rejected / blocked on YouTube,
  never one used in another compilation within REUSE_DAYS. Best first: views (VideoStat), the quality score, the
  most-replayed heat. One moment per source video, at most two per creator.
* The footage is the clip's own SOURCE (never the finished Short with its cover / sticker): the moment is widened to
  about a minute around the clip and taken from (1) a section already on the server, (2) a download on the server,
  (3) the helper PC — the same "source" job a render uses (the helper posts to /api/worker/source/<that clip>; the
  server keeps it for the compilation, the clip itself is not touched), (4) as a last resort the clip's own raw
  section or body.mp4. Once the video is made the segment files are deleted (only out.mp4 + thumb.jpg stay).
* It is a normal Clip + Project row (Project.mode "compilation", Clip.aspect "16:9", Clip.kw["long"], kw["basis"] so
  the re-spacing keeps its time): the dashboard, the upload loop, thumbnails, alerts, archive and analytics treat it
  like any other video. Shorts-only steps are off for it (Shorts cover, sticker, title band, reminder; no #shorts).
  Any re-render of it (dashboard, watchdog, restart, bulk fixes) comes back here through render.run_render.
* When it is made: only in the quiet hours (00:30-05:30 IST) — or at once when its publish time is less than 12 h away —
  so the single render worker is never held for long while Shorts are being made. Outside those hours it waits as a
  draft ("made at the next quiet hour"); the timed job starts it. At most MAX_TRIES failed attempts, then it stops.
* Budget (YouTube's quota day is the Pacific day, quota.pt_day_of): its Pacific day never holds more than
  quota.capacity() videos, it takes the place of one Short of that day (the latest one not on YouTube yet moves to the
  end of the line), never two long videos on one day and never at the same minute as another video. When no Short of
  that day can move (all already on YouTube), the next day where one can is used (at most 7 days later), else the
  week is skipped with the reason.
* Settings: Super Admin switch "videos.long" (app/acl.py, default on; off = nothing made, a made one waits, one waiting
  for the helper is cancelled); account setting "long_video" {on, per_week 1-3, day 0-6 (Mon=0), hour 0-23 India
  time, min_minutes 3-12} — on by default for the owner's copy, off for customers until they switch it on.
"""
import json
import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import update

from .config import DATA_DIR, FONTS_DIR, ffmpeg_bin
from .db import Clip, Destination, Project, SessionLocal, VideoStat, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)

PERM = "videos.long"
KEY = "long_video"  # the account's own setting (JSON)
STATE_KEY = "long_video_state"  # {dest id: {at, target, made, skipped, why}} for the card
USED_KEY = "long_video_used"  # {clip id: when it went into a compilation} (kept REUSE_DAYS)
MODE = "compilation"  # Project.mode of a compilation
IST = timezone(timedelta(hours=5, minutes=30))
W, H, FPS = 1920, 1080, 30
INTRO_S, END_S = 3.0, 6.0
MIN_CLIPS = 8  # fewer good clips than this: the week is skipped (and the card says why)
MIN_BUILD = 6  # segments that must still be there when it is made (some downloads may fail)
MAX_SEGS = 12
SEG_MIN, SEG_MAX = 15.0, 75.0  # seconds per segment
CHAPTER_MIN = float(os.getenv("LONG_VIDEO_MIN_SEG") or "10")  # YouTube: every chapter at least 10 s long
TOTAL_MAX = 12 * 60
REUSE_DAYS = 30
PER_CREATOR = 2
BUILD_AHEAD = timedelta(days=3)  # planned at most this long before its publish time
MIN_AHEAD = timedelta(hours=30)  # its publish time is at least this far away when it is planned
NOW_AHEAD = timedelta(days=14)  # "Make one now" looks this far for a free day
LATE_DAYS = 7  # no Short of the planned day can make room: the next day where one can, at most this many days later
FETCH_MAX = timedelta(hours=10)  # waiting for the helper PC at most this long, then made with what is there
URGENT = timedelta(hours=12)  # publish time closer than this: made at once, quiet hour or not
RETRY_SKIPPED = timedelta(hours=12)
MAX_TRIES = 3  # failed builds of one compilation, then it stops (never a crash loop through recover())
QUIET_IST = (0, 30, 5, 30)  # 00:30-05:30 India time: few people watch, nothing else is being made
THREADS = int(os.getenv("LONG_VIDEO_THREADS") or "2")  # x264 threads: the small server keeps room for the web app
PRESET = os.getenv("LONG_VIDEO_PRESET") or "superfast"  # ~1/3 less CPU than veryfast; YouTube encodes it again anyway
CRF = os.getenv("LONG_VIDEO_CRF") or "21"
DEFAULTS = {"on": True, "per_week": 1, "day": 5, "hour": 11, "min_minutes": 8}
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
BAD_YT = ("removed", "rejected", "blocked")
MOVABLE = ("queued", "rendered", "draft", "fetching", "rendering")
WAIT_NOTE = "Long video: made at the next quiet hour (00:30-05:30 India time), so Shorts are never held up."
STATUS_TTL = 3600  # the card's "good clips now" count is worked out at most once an hour
_lock = threading.RLock()  # kw["long"] read-modify-write (helper deliveries can arrive side by side)
_building: set = set()  # (customer, clip id) being made right now
_status_cache: dict = {}


def _tid() -> int:
    try:
        from . import tenant

        return int(tenant.current())
    except Exception:  # noqa: BLE001
        return 1


# ---------------------------------------------------------------- settings
def _default_on() -> bool:
    """On for the owner's copy; customers switch it on themselves."""
    try:
        from . import tenant

        return tenant.current() == tenant.OWNER
    except Exception:  # noqa: BLE001
        return True


def settings() -> dict:
    try:
        v = json.loads(get_setting(KEY) or "{}")
    except (TypeError, ValueError):
        v = {}
    v = v if isinstance(v, dict) else {}
    out = {**DEFAULTS, "on": _default_on()}
    out.update({k: v[k] for k in DEFAULTS if k in v})
    return clean(out)


def clean(v: dict) -> dict:
    def num(x, lo, hi, d):
        try:
            return min(hi, max(lo, int(x)))
        except (TypeError, ValueError):
            return d
    return {"on": bool(v.get("on", True)), "per_week": num(v.get("per_week"), 1, 3, 1), "day": num(v.get("day"), 0, 6, 5),
            "hour": num(v.get("hour"), 0, 23, 11), "min_minutes": num(v.get("min_minutes"), 3, 12, 8)}


def save(**kw) -> dict:
    cur = settings()
    cur.update({k: v for k, v in kw.items() if k in DEFAULTS and v is not None})
    cur = clean(cur)
    set_setting(KEY, json.dumps(cur))
    _status_cache.clear()
    if not cur["on"]:
        cancel_waiting("Cancelled: long videos were switched off.")
    return cur


def allowed() -> bool:
    try:
        from . import acl

        return acl.feature(PERM)
    except Exception:  # noqa: BLE001  (no account context: a tool on the PC)
        return True


def _load(key: str) -> dict:
    try:
        v = json.loads(get_setting(key) or "{}")
    except (TypeError, ValueError):
        v = {}
    return v if isinstance(v, dict) else {}


def _note_state(did: int, **kw):
    with _lock:
        st = _load(STATE_KEY)
        st[str(did)] = {**(st.get(str(did)) or {}), **kw, "at": utcnow().isoformat() + "Z"}
        set_setting(STATE_KEY, json.dumps(st))


def _long_film(c) -> bool:
    """A 16:9 cinematic film (app/films.py) holds a day's long-video place too."""
    kw = getattr(c, "kw", None)
    return bool(isinstance(kw, dict) and isinstance(kw.get("film"), dict) and kw["film"].get("format") == "long")


def is_long(c) -> bool:
    return bool(isinstance(getattr(c, "kw", None), dict) and c.kw.get("long"))


# ---------------------------------------------------------------- when
def days_for(cfg: dict) -> list[int]:
    n, d = cfg["per_week"], cfg["day"]
    return sorted({(d - k * 7 // n) % 7 for k in range(n)})


def targets(cfg: dict, now: datetime, until: timedelta) -> list[datetime]:
    """Publish times (naive UTC) on the account's days at its hour (India time), from MIN_AHEAD to `until` ahead."""
    days = days_for(cfg)
    loc = now.replace(tzinfo=timezone.utc).astimezone(IST)
    out = []
    for k in range(0, until.days + 9):
        day = (loc + timedelta(days=k)).replace(hour=cfg["hour"], minute=0, second=0, microsecond=0)
        if day.weekday() not in days:
            continue
        t = day.astimezone(timezone.utc).replace(tzinfo=None)
        if now + MIN_AHEAD <= t <= now + until:
            out.append(t)
    return out


def _week(t: datetime) -> str:
    y, w, _ = t.replace(tzinfo=timezone.utc).astimezone(IST).isocalendar()
    return f"{y}-W{w:02d}"


def quiet(now: datetime) -> bool:
    loc = now.replace(tzinfo=timezone.utc).astimezone(IST)
    m = loc.hour * 60 + loc.minute
    return QUIET_IST[0] * 60 + QUIET_IST[1] <= m < QUIET_IST[2] * 60 + QUIET_IST[3]


def may_build(c, now: datetime | None = None) -> bool:
    """Start (or resume) making it now? In the quiet hours, or when its publish time is less than URGENT away."""
    now = now or utcnow()
    return quiet(now) or bool(c is not None and c.publish_at and c.publish_at - now < URGENT)


def compilations(s, dest_id: int | None = None) -> list:
    q = s.query(Clip).join(Project, Project.id == Clip.project_id).filter(Project.mode == MODE)
    if dest_id is not None:
        q = q.filter(Clip.destination_id == dest_id)
    return [c for c in q.order_by(Clip.id).all() if is_long(c)]


def next_target(s, did: int, cfg: dict, now: datetime, until: timedelta, include_failed: bool = True) -> datetime | None:
    """The first planned publish time (the setting's day and hour) without a compilation, in a week with room. Weeks
    are counted by the PLANNED time, never by where the video was moved. include_failed=False ("Make one now"): a
    compilation that failed does not hold its day."""
    mine = [c for c in compilations(s, did) if c.removed_at is None and (include_failed or c.status != "failed")]
    taken, weeks = set(), {}
    for c in mine:
        t = _dt((c.kw or {}).get("long", {}).get("target"))
        if t is None:
            continue
        taken.add(_iso(t))
        weeks[_week(t)] = weeks.get(_week(t), 0) + 1
    for t in targets(cfg, now, until):
        if _iso(t) in taken or weeks.get(_week(t), 0) >= cfg["per_week"]:
            continue
        return t
    return None


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() + "Z" if t else None


def _dt(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).rstrip("Z")) if v else None
    except ValueError:
        return None


# ---------------------------------------------------------------- which clips
def _licensed(p: Project) -> bool:
    from .ingest import is_cc

    if p.mode == "cc":
        return is_cc(p.license)
    if p.mode == "permission":
        return bool((p.permission_note or "").strip())
    return False


def problem(c: Clip | None, p: Project | None) -> str:
    """Why this clip may NOT be (or no longer be) in a compilation; '' = fine. Used when picking and right before the
    upload (a clip deleted, removed or rejected on YouTube, kept private, its licence, its creator blocked, the
    quality check) — the topic and the 30 days are only checked when picking."""
    from . import quality, strikes

    if c is None or p is None:
        return "clip deleted"
    if c.removed_at is not None or c.status in ("held",):
        return "removed from the channel"
    if c.kept_private:
        return "kept private on YouTube"
    if any(str(c.yt_state or "").startswith(b) for b in BAD_YT):
        return "removed / rejected / blocked on YouTube"
    if not _licensed(p):
        return "licence does not allow reuse"
    if strikes.is_blocked(p.channel_url):
        return "creator on the never-use list"
    if quality.failing(c) or (c.error or "").startswith(quality.NOTE):
        return "rejected by the quality check"
    if (c.error or "").startswith("Parked:"):
        return "off topic"
    return ""


def used_recently(s, now: datetime) -> set[int]:
    since = now - timedelta(days=REUSE_DAYS)
    out = {int(k) for k, v in _load(USED_KEY).items() if (_dt(v) or now) >= since and str(k).isdigit()}
    for c in compilations(s):
        if (c.created_at or now) >= since:
            out |= {int(x["cid"]) for x in (c.kw or {}).get("long", {}).get("segs", [])}
    return out


def _views(s, ids: list[str]) -> dict:
    if not ids:
        return {}
    return {v: n or 0 for v, n in s.query(VideoStat.video_id, VideoStat.views).filter(VideoStat.video_id.in_(ids))}


def candidates(s, dest_id: int, now: datetime | None = None) -> tuple[list[dict], dict]:
    """(good clips best first, {reason: how many were left out})."""
    from . import niche_guard, quality

    now = now or utcnow()
    prof = niche_guard.profile(s, dest_id)
    used = used_recently(s, now)
    rows = (s.query(Clip, Project).join(Project, Project.id == Clip.project_id)
            .filter(Clip.destination_id == dest_id, Clip.status.in_(["queued", "uploaded"]), Clip.removed_at.is_(None),
                    Clip.kept_private.isnot(True), Clip.pc_item_id.is_(None)).all())
    views = _views(s, [c.youtube_id for c, _p in rows if c.youtube_id])
    out, skipped = [], {}

    def skip(why):
        skipped[why] = skipped.get(why, 0) + 1

    for c, p in rows:
        if p.mode == MODE or is_long(c):
            continue
        why = problem(c, p)
        if not why and niche_guard.why_off(prof, p.title, p.tags, p.channel_url, p.mode):
            why = "off topic"
        if not why and c.id in used:
            why = f"used in a compilation in the last {REUSE_DAYS} days"
        if not why and (not p.video_id or (c.end or 0) - (c.start or 0) < 5):
            why = "no source video"
        if why:
            skip(why)
            continue
        q = (c.quality or {}).get("score")
        try:
            heat = quality._heat(p, float(c.start or 0), float(c.end or 0))
        except Exception:  # noqa: BLE001
            heat = None
        v = views.get(c.youtube_id, 0) if c.youtube_id else 0
        score = 30 * math.log10(1 + v) + 0.4 * (q if q is not None else 50) + 15 * (heat or 0)
        out.append({"cid": c.id, "pid": p.id, "vid": p.video_id, "cs": float(c.start), "ce": float(c.end),
                    "dur": float(p.duration or 0), "title": p.title or "", "clip_title": c.title or "",
                    "creator": p.channel or "", "url": p.channel_url or "", "mode": p.mode, "views": v,
                    "score": round(score, 2), "tags": list(p.tags or [])[:15] + list(c.tags or [])[:15]})
    out.sort(key=lambda x: (-x["score"], x["cid"]))
    best, per_video, per_creator = [], set(), {}
    for x in out:  # one moment per source video, at most PER_CREATOR per creator: a varied video
        k = (x["url"] or x["creator"]).lower()
        if x["pid"] in per_video or per_creator.get(k, 0) >= PER_CREATOR:
            skip("same source video / creator already in")
            continue
        per_video.add(x["pid"])
        per_creator[k] = per_creator.get(k, 0) + 1
        best.append(x)
    return best, skipped


def windows(picks: list[dict], min_minutes: int) -> list[dict]:
    """Each clip widened to about a minute of its source (the moment in the middle), so N segments fill the video."""
    n = max(1, len(picks))
    want = min(SEG_MAX, max(SEG_MIN, (min_minutes * 60 + 45) / n))
    out = []
    for x in picks:
        l0 = x["ce"] - x["cs"]
        L = max(l0, want)
        extra = L - l0
        ws = max(0.0, x["cs"] - extra * 0.4)
        we = ws + L
        if x["dur"] and we > x["dur"]:
            we = x["dur"]
            ws = max(0.0, we - L)
        out.append({**x, "ws": round(ws, 2), "we": round(we, 2)})
    return out


# ---------------------------------------------------------------- names and words
def _food(s, dest_id: int) -> bool:
    from . import niche_guard

    try:
        prof = niche_guard.profile(s, dest_id)
    except Exception:  # noqa: BLE001
        prof = None
    text = ((prof or {}).get("label") or "").lower()
    return "food" in text or "recipe" in text or "cook" in text or bool(prof and {"food", "street"} <= set(prof["stems"]))


def topic_for(s, dest_id: int) -> str:
    """The words for the title: "Indian Street Food" on a food channel, else the channel's niche, else "Best"."""
    if _food(s, dest_id):
        return "Indian Street Food"
    from . import niches
    from .db import Channel

    for (key,) in s.query(Channel.niche).filter(Channel.destination_id == dest_id, Channel.niche.isnot(None)):
        if key in niches.BY_KEY:
            return niches.BY_KEY[key]["label"].split("/")[0].split("&")[0].strip().title()[:30]
        if str(key).startswith("custom:"):
            return str(key).split(":", 1)[1].replace("-", " ").title()[:30]
    return "Best"


_EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍⬀-⯿⌀-⏿]+")


def plain(t: str) -> str:
    return " ".join(_EMOJI.sub("", str(t or "")).replace("<", "").replace(">", "").split())


def dish_name(title: str, channel: str = "") -> str:
    """A short name for a segment (its dish / topic), from the source title. No AI: hooks.core_topic."""
    try:
        from .hooks import core_topic

        t = core_topic(title, channel)
    except Exception:  # noqa: BLE001
        t = ""
    t = plain(t or re.split(r"\s[|\-–—]\s|[|!?]", plain(title))[0])
    if t and not t.isupper():  # one SHOUTED word in a normal title is written normally ("Street FOOD" -> "Street Food")
        t = " ".join(w.capitalize() if len(w) > 3 and w.isupper() else w for w in t.split())
    if len(t) > 42:
        t = t[:42].rsplit(" ", 1)[0] + "…"
    return t or "Street food"


TITLES = {
    "en": ["Top {n} {t} Moments This Week 🔥", "{n} {t} Moments You Have To See This Week 😱",
           "Best {t} of the Week: Top {n} Moments 🤤", "This Week's Top {n} {t} Moments (Countdown) 👀"],
    "hinglish": ["Is Hafte Ke Top {n} {t} Moments 🔥", "Top {n} {t} Moments Jo Miss Nahi Karne 😱",
                 "Hafte Ka Best {t}: Top {n} Moments 🤤"],
    "hi": ["इस हफ़्ते के टॉप {n} {t} पल 🔥", "{t}: इस हफ़्ते के {n} सबसे बढ़िया पल 😱"],
}
OUTRO = {"food": "Subscribe for daily street food", "other": "Subscribe for more every day"}


def title_for(n: int, topic: str, dishes: list[str], lang: str, week: str) -> str:
    opts = TITLES.get(lang) or TITLES["en"]
    k = int(re.sub(r"\D", "", week or "0") or 0)
    base = opts[k % len(opts)].format(n=n, t=topic if topic != "Best" else "Best")
    names = [d for d in dishes if d and d.lower() not in base.lower()][:2]
    if names:
        more = base + " | " + ", ".join(names) + " & More"
        if len(more) <= 100:
            return more
    return base[:100]


def _fmt(t: float) -> str:
    t = int(round(t))
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60:02d}:{t % 60:02d}"


def meta(segs: list[dict], starts: list[float], topic: str, channel: str, lang: str, week: str,
         total: float | None = None) -> dict:
    """Title, description (chapters, every creator's credit and licence line) and tags. `segs` in play order."""
    from .metadata import LICENSE_LINE, MAX_HASHTAGS, _cut, tag_chars

    n = len(segs)
    order = list(reversed(segs))  # #1 first in the title's dish list
    dishes = [x["name"] for x in order]
    title = title_for(n, topic, dishes, lang, week)
    food = topic == "Indian Street Food"
    what = f"{topic} moments" if topic != "Best" else "moments"
    lines = [f"The best {what} of the week on {plain(channel) or 'this channel'} — {n} clips, counting down to #1.", ""]
    lines.append("Chapters")
    for i, (x, st) in enumerate(zip(segs, starts)):
        lab = f"#{x['num']} {x['name']}"
        lines.append(f"00:00 Intro · {lab}" if i == 0 else f"{_fmt(st)} {lab}")
    lines += ["", "Credits — every clip is used under its licence; all rights stay with the creators:"]
    for x in segs:
        link = f"https://youtu.be/{x['vid']}?t={int(x.get('ws') or 0)}" if x.get("vid") else (x.get("url") or "")
        lines.append(f"#{x['num']} {x['name']} — Credit: {plain(x['creator']) or 'the creator'} — {link}")
        lic = LICENSE_LINE.get(x.get("mode") or "", "")
        if lic:
            lines.append("   " + lic)
    tags_all = []
    for x in segs:
        tags_all += [t for t in (x.get("tags") or []) if t]
    base_tags = (["indian street food", "street food", "street food compilation", "food compilation", "indian food"]
                 if food else [topic.lower(), f"{topic.lower()} compilation", "compilation", "best of the week"])
    hashtags = (["#streetfood", "#indianfood", "#foodie"] if food else
                ["#" + re.sub(r"\W", "", topic.lower()), "#compilation"])[:MAX_HASHTAGS]
    lines += ["", " ".join(hashtags)]
    tags, seen = [], set()
    for t in base_tags + tags_all + [plain(x["creator"]) for x in segs]:
        t = plain(t).strip().strip("#")
        if not t or t.lower() in seen or t.lower() == "shorts":
            continue
        if tag_chars(tags + [t]) > 480:
            continue
        seen.add(t.lower())
        tags.append(t)
    return {"title": title, "description": _cut("\n".join(lines).strip(), 4900), "tags": tags}


# ---------------------------------------------------------------- the publish time (Pacific day = YouTube's quota day)
def _posts(s) -> tuple[int, str | None, int]:
    from . import tuneups

    try:
        v = json.loads(get_setting(tuneups.POSTS_KEY) or "{}")
    except (TypeError, ValueError):
        v = {}
    n = int(v.get("n") or 0)
    times = v.get("times")
    tz = int(v.get("tz_offset") if v.get("tz_offset") is not None else tuneups.IST)
    if not n:
        from .db import Channel

        ch = s.query(Channel).filter(Channel.post_times.isnot(None), Channel.post_times != "").first()
        if ch:
            times, tz = ch.post_times, int(ch.tz_offset or 0)
            n = len([x for x in ch.post_times.split(",") if x.strip()])
    return max(1, n), times, tz


def place(s, dest_id: int, target: datetime, skip_id: int | None = None, long: bool = True) -> dict:
    """Where the compilation goes: {"slot", "moved", "late_days"} or {"skipped": why}. Changes (a Short moved to the
    end of its line) are flushed in `s`; the caller commits them together with the compilation, or rolls back.

    Per Pacific day (YouTube's quota day): never more than quota.capacity() videos, never two long videos, never at the
    same minute as another video. It takes one Short's place: when the day is full (or this channel already has its
    posts-a-day there) the latest Short of that day that is not on YouTube yet — this channel's first — moves to the end
    of its line. If none can move, the next day where one can (at most LATE_DAYS later)."""
    from . import quota
    from .autopilot import HOLDS_SLOT, SLOT_LOCK, _next_slot

    cap = quota.capacity()
    n, times, tz = _posts(s)
    why = "every day of the week after it is full of videos already on YouTube"
    with SLOT_LOCK:
        for k in range(LATE_DAYS + 1):
            slot = target + timedelta(days=k)
            pday = quota.pt_day_of(slot)
            rows = [x for x in s.query(Clip).filter(Clip.status.in_(HOLDS_SLOT), Clip.publish_at.isnot(None),
                                                    Clip.publish_at.between(slot - timedelta(hours=36),
                                                                            slot + timedelta(hours=36)))
                    if x.id != skip_id and quota.pt_day_of(x.publish_at) == pday]
            if any(abs((x.publish_at - slot).total_seconds()) < 60 for x in rows):
                why = "another video already goes public at that minute"
                continue
            if long and any(is_long(x) or _long_film(x) for x in rows):  # (a story SHORT may share the long video's day)
                why = "that day already has a long video"
                continue
            mine = [x for x in rows if x.destination_id == dest_id]
            if len(rows) < cap and len(mine) < n:
                return {"slot": slot, "moved": None, "late_days": k}  # room without moving anything
            movable = [x for x in rows if x.youtube_id is None and x.status in MOVABLE and x.pc_item_id is None
                       and not (x.kw or {}).get("basis")]
            pick = [x for x in movable if x.destination_id == dest_id] or (movable if len(rows) >= cap else [])
            if not pick:
                why = "every Short of that day is already on YouTube"
                continue
            m = max(pick, key=lambda x: (x.publish_at, x.id))
            was = m.publish_at
            m.publish_at = None
            s.flush()
            m.publish_at = _next_slot(s, 24, m.destination_id, times, tz)
            s.flush()
            return {"slot": slot, "moved": {"cid": m.id, "from": _iso(was), "to": _iso(m.publish_at)}, "late_days": k}
    return {"skipped": f"no day from {_iso(target)[:10]} to {LATE_DAYS} days later could take it ({why})"}


# ---------------------------------------------------------------- planning (rows)
def plan(dest_id: int, target: datetime, cfg: dict | None = None, by: str = "timed") -> dict:
    """Pick the clips, find the day, create the compilation's rows (status "draft": made by the render worker at the
    next quiet hour, or at once when urgent). {"cid", ...} or {"skipped": why}."""
    cfg = cfg or settings()
    now = utcnow()
    with SessionLocal() as s:
        d = s.get(Destination, dest_id)
        if d is None:
            return {"skipped": "channel not found"}
        picks, left_out = candidates(s, dest_id, now)
        if len(picks) < MIN_CLIPS:
            why = (f"only {len(picks)} good clip(s) for {d.name or 'this channel'} (at least {MIN_CLIPS} needed: on topic, "
                   "licensed for reuse, not rejected, creator not blocked, not used in the last 30 days)")
            if left_out:
                why += ". Left out: " + ", ".join(f"{v} {k}" for k, v in sorted(left_out.items(), key=lambda kv: -kv[1])[:4])
            _note_state(dest_id, skipped=why, target=_iso(target), tried=_iso(now))
            return {"skipped": why}
        placed = place(s, dest_id, target)
        if placed.get("skipped"):
            s.rollback()
            why = "Long video for " + _iso(target)[:10] + " skipped: " + placed["skipped"]
            _note_state(dest_id, skipped=why, target=_iso(target), tried=_iso(now))
            return {"skipped": why}
        n = min(MAX_SEGS, len(picks), max(MIN_CLIPS, int(cfg["min_minutes"] * 60 // 50)))
        segs = windows(picks[:n], cfg["min_minutes"])
        while sum(x["we"] - x["ws"] for x in segs) + INTRO_S + END_S > TOTAL_MAX and len(segs) > MIN_CLIPS:
            segs = windows(segs[:-1], cfg["min_minutes"])
        segs = list(reversed(segs))  # countdown: the best one last (#1)
        for i, x in enumerate(segs):
            x["num"] = len(segs) - i
            x["name"] = dish_name(x["title"], x["creator"])
            x["state"] = "plan"
        topic = topic_for(s, dest_id)
        from .metadata import lang_of

        week = _week(target)
        lang = lang_of(Clip(destination_id=dest_id))
        m = meta(segs, [0.0] * len(segs), topic, d.name or "", lang, week)
        p = Project(url="", video_id=None, title=m["title"], channel=d.name or "", channel_url=None,
                    license="Compilation of the channel's own licensed clips (each creator credited)", mode=MODE,
                    permission_note="Every segment: CC BY or the creator's permission (see the description)",
                    description=m["description"], tags=m["tags"], duration=0)
        s.add(p)
        s.flush()
        est = sum(x["we"] - x["ws"] for x in segs) + INTRO_S + END_S
        words = (f"TOP {len(segs)} STREET FOOD" if topic == "Indian Street Food" else f"TOP {len(segs)} {topic.upper()}")[:60]
        c = Clip(project_id=p.id, start=0.0, end=round(est, 2), aspect="16:9", title=m["title"],
                 description=m["description"], tags=m["tags"], destination_id=dest_id, autoqueue=True,
                 meta_edited=True, short_cover=False, reframe=False, frame_title=False, cta_on=False, sub_anim_on=False,
                 sub_anim_v=0, credit_on=False, status="draft", error=WAIT_NOTE, publish_at=placed["slot"], thumb_text=words,
                 quality={"override": True, "by": "long", "note": "made only from clips that passed the quality check"},
                 kw={"basis": "long", "long": {"v": 2, "target": _iso(target), "week": week, "topic": topic, "lang": lang,
                                               "by": by, "segs": segs, "at": _iso(now), "moved": placed["moved"],
                                               "late_days": placed["late_days"], "tries": 0}})
        s.add(c)
        s.commit()
        cid = c.id
        with _lock:
            used = _load(USED_KEY)
            since = now - timedelta(days=REUSE_DAYS + 5)
            used = {k: v for k, v in used.items() if (_dt(v) or now) >= since}
            used.update({str(x["cid"]): _iso(now) for x in segs})
            set_setting(USED_KEY, json.dumps(used))
        _note_state(dest_id, made=cid, target=_iso(target), skipped=None, publish=_iso(placed["slot"]))
    _status_cache.clear()
    try:
        from . import acl

        acl.record_here(PERM, f"Long video planned: {m['title'][:100]} (#{cid}, {len(segs)} clips)")
    except Exception:  # noqa: BLE001
        pass
    return {"cid": cid, "segs": len(segs), "publish_at": _iso(placed["slot"]), "moved": placed["moved"],
            "late_days": placed["late_days"]}


def make(dest_id: int, target: datetime, cfg: dict | None = None, by: str = "timed") -> dict:
    """Plan it, and start making it when that is allowed now (else the timed job starts it at the quiet hour)."""
    res = plan(dest_id, target, cfg, by)
    if res.get("cid"):
        with SessionLocal() as s:
            start = may_build(s.get(Clip, res["cid"]))
        res["when"] = "now" if start else "quiet"
        if start:
            _submit(res["cid"])
    return res


def _submit(cid: int):
    from .jobs import executor
    from .render import run_render

    executor.submit(run_render, cid)  # by its usual name: the watchdog sees the job (run_render comes here)


# ---------------------------------------------------------------- the footage
def workdir(cid: int) -> Path:
    return DATA_DIR / "clips" / str(cid)


def seg_file(cid: int, x: dict) -> Path:
    return workdir(cid) / "seg" / f"{x['cid']}_{int(x['ws'])}_{int(x['we']) + 1}.mp4"


def _local(x: dict) -> tuple[Path, float, float] | None:
    """The clip's own raw section or body.mp4 on the server: (file, lead, seconds) — the narrower last resort."""
    d = DATA_DIR / "clips" / str(x["cid"])
    raw = d / "src" / f"src_{int(x['cs'])}_{int(x['ce']) + 1}.mp4"
    if raw.exists() and raw.stat().st_size > 1000:
        return raw, x["cs"] - int(x["cs"]), x["ce"] - x["cs"]
    body = d / "body.mp4"
    if body.exists() and body.stat().st_size > 1000:
        return body, 0.0, x["ce"] - x["cs"]
    return None


def _covering(x: dict) -> tuple[Path, float, float] | None:
    """A section already on the server that covers the whole widened window (e.g. from an earlier render)."""
    src = DATA_DIR / "clips" / str(x["cid"]) / "src"
    if not src.exists():
        return None
    for f in src.glob("src_*_*.mp4"):
        m = re.fullmatch(r"src_(\d+)_(\d+)\.mp4", f.name)
        if m and int(m.group(1)) <= x["ws"] and int(m.group(2)) >= x["we"] and f.stat().st_size > 1000:
            return f, x["ws"] - int(m.group(1)), x["we"] - x["ws"]
    return None


def _set_segs(cid: int, fn) -> dict | None:
    """Change kw["long"] of a compilation under the lock (fresh read, one write): fn(segs, long_dict)."""
    with _lock, SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_long(c):
            return None
        lg = dict(c.kw["long"])
        segs = [dict(x) for x in lg.get("segs", [])]
        fn(segs, lg)
        lg["segs"] = segs
        c.kw = {**c.kw, "long": lg}
        s.commit()
        return lg


OUT_STATES = ("gone", "blocked", "dropped", "late")


def gather(cid: int, allow_helper: bool = True) -> str:
    """Get every segment's footage. 'ready' | 'helper' (waiting for the helper PC) | 'gone' (the clip is gone)."""
    from . import strikes, workers
    from .ingest import download_section, is_bot_block

    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_long(c):
            return "gone"
        segs = [dict(x) for x in c.kw["long"].get("segs", [])]
        since = _dt(c.kw["long"].get("fetch_since"))
    blocked_server = False
    for x in segs:
        if x.get("state") in OUT_STATES:
            continue
        if x.get("state") in ("have", "local"):
            if x.get("path") and Path(x["path"]).exists():
                continue
            x["state"] = "plan"  # the file went (deleted after the last build): fetched again
        if strikes.is_blocked(x.get("url")):
            x["state"] = "blocked"
            continue
        f = seg_file(cid, x)
        if f.exists() and f.stat().st_size > 1000:
            x.update(state="have", path=str(f), lead=round(x["ws"] - int(x["ws"]), 3), sec=x["we"] - x["ws"])
            continue
        cov = _covering(x)
        if cov:
            x.update(state="have", path=str(cov[0]), lead=round(cov[1], 3), sec=cov[2])
            continue
        if x.get("state") == "want":
            continue  # the helper PC was asked
        if not blocked_server and not os.getenv("LONG_VIDEO_NO_SERVER_DL"):
            try:
                got = download_section(x["vid"], x["ws"], x["we"], f.parent / f"dl_{x['cid']}")
                f.parent.mkdir(parents=True, exist_ok=True)
                Path(got).replace(f)
                x.update(state="have", path=str(f), lead=round(x["ws"] - int(x["ws"]), 3), sec=x["we"] - x["ws"])
                continue
            except Exception as e:  # noqa: BLE001
                if is_bot_block(e):
                    blocked_server = True  # the server is blocked: the rest goes to the helper at once
                else:
                    log.info("long video %s: segment %s: %s", cid, x["cid"], str(e)[:150])
            finally:
                shutil.rmtree(f.parent / f"dl_{x['cid']}", ignore_errors=True)
        x["state"] = "want"
    helper = allow_helper and workers.any_recent("source")
    late = since is not None and utcnow() - since > FETCH_MAX
    wanting = [x for x in segs if x.get("state") == "want"]
    if wanting and helper and not late:
        def put(cur, lg):
            byk = {(y["cid"], y["ws"]): y for y in segs}
            for i, y in enumerate(cur):
                n = byk.get((y["cid"], y["ws"]))
                if n and y.get("state") not in ("have",):
                    keep = {k: y[k] for k in ("lease", "tries") if k in y}
                    cur[i] = {**n, **keep}
            lg["fetch_since"] = lg.get("fetch_since") or _iso(utcnow())
        _set_segs(cid, put)
        return "helper"
    for x in wanting:  # no helper (or waited long enough): the clip's own narrower section, else left out
        loc = _local(x)
        if loc:
            x.update(state="local", path=str(loc[0]), lead=round(loc[1], 3), sec=loc[2])
        else:
            x["state"] = "gone"

    def final(cur, lg):
        byk = {(y["cid"], y["ws"]): y for y in segs}
        for i, y in enumerate(cur):
            cur[i] = byk.get((y["cid"], y["ws"]), y)
        lg.pop("fetch_since", None)
    _set_segs(cid, final)
    return "ready"


# ---------------------------------------------------------------- the helper PC (the same "source" job as a render)
def cancel_waiting(why: str) -> int:
    """Compilations waiting for the helper PC are cancelled (their helper jobs end with them)."""
    n = 0
    with SessionLocal() as s:
        for c in s.query(Clip).filter(Clip.status.in_(["fetching", "draft"])).all():
            if is_long(c) and c.youtube_id is None:
                c.status, c.error, c.job_lease, c.fetch_since, c.autoqueue = "failed", why, None, None, False
                n += 1
        s.commit()
    return n


def helper_jobs(now: datetime, lease: timedelta, room, give=None) -> list[dict]:
    """Jobs for a helper's poll (main._collect_jobs): one "source" job per segment still wanted. clip_id is the
    clip the segment comes from — the helper posts the file to /api/worker/source/<that clip>, and deliver() keeps it.
    room() = may one more download be handed out; give(job) hands it out at once (so room() counts it)."""
    jobs = []
    with SessionLocal() as s:
        ids = [c.id for c in s.query(Clip).filter(Clip.status == "fetching").order_by(Clip.id).all() if is_long(c)]
    if ids and (not allowed() or not settings()["on"]):
        cancel_waiting("Cancelled: long videos are switched off for this account.")
        return []
    for cid in ids:
        picked = []

        def take(segs, lg):
            for x in segs:
                if x.get("state") != "want" or not room():
                    continue
                if int(x.get("tries") or 0) >= 3:
                    x["state"] = "gone"
                    continue
                ls = _dt(x.get("lease"))
                if ls and ls > now - lease:
                    continue
                if any(j["clip_id"] == x["cid"] for j in jobs + picked):
                    continue  # one job per source clip at a time (the delivery address is the clip)
                x["lease"], x["tries"] = _iso(now), int(x.get("tries") or 0) + 1
                job = {"type": "source", "clip_id": x["cid"], "video_id": x["vid"], "start": x["ws"], "end": x["we"]}
                picked.append(job)
                if give is not None:
                    give(job)
        _set_segs(cid, take)
        jobs += picked
    return jobs


def wanted(cid: int) -> int | None:
    """The compilation waiting for a segment from clip `cid` (None = no compilation wants it)."""
    with SessionLocal() as s:
        for c in s.query(Clip).filter(Clip.status == "fetching").order_by(Clip.id).all():
            if is_long(c) and any(x["cid"] == cid and x.get("state") == "want" for x in c.kw["long"].get("segs", [])):
                return c.id
    return None


def deliver(cid: int, file) -> dict:
    """The helper sent a segment (posted for clip `cid`): kept for the compilation; the clip itself is not touched."""
    lid = wanted(cid)
    if lid is None:
        return {"ok": False, "why": "not wanted"}
    with SessionLocal() as s:
        x = next(x for x in s.get(Clip, lid).kw["long"]["segs"] if x["cid"] == cid and x.get("state") == "want")
    dest = seg_file(lid, x)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.stem + f".{os.getpid()}.{int(time.time() * 1000)}.part")
    size = 0
    with open(tmp, "wb") as f:
        while chunk := file.read(1024 * 1024):
            size += len(chunk)
            if size > 900 * 1024 * 1024:
                f.close()
                tmp.unlink(missing_ok=True)
                raise ValueError("File too large")
            f.write(chunk)
    tmp.replace(dest)
    left = []

    def got(segs, lg):
        for y in segs:
            if y["cid"] == cid and y.get("state") == "want":
                y.update(state="have", path=str(dest), lead=round(y["ws"] - int(y["ws"]), 3), sec=y["we"] - y["ws"])
        left.extend(y for y in segs if y.get("state") == "want")
    _set_segs(lid, got)
    if not left:
        _resume(lid)
    return {"ok": True, "long_video": lid}


def seg_failed(cid: int, error: str) -> bool:
    """The helper could not get a segment: the lease ends now (tried again; after 3 tries it is left out)."""
    lid = wanted(cid)
    if lid is None:
        return False

    from .botpause import is_bot

    bot = is_bot(error)  # YouTube's bot check on the helper: not this segment's fault (main.worker_fail starts the pause)

    def fail(segs, lg):
        for y in segs:
            if y["cid"] == cid and y.get("state") == "want":
                y["lease"] = None
                if bot:
                    y["tries"] = max(0, int(y.get("tries") or 0) - 1)  # the try is given back
                elif int(y.get("tries") or 0) >= 3 or "private" in error.lower() or "removed" in error.lower():
                    y["state"] = "gone"
    lg = _set_segs(lid, fail)
    if lg and not any(y.get("state") == "want" for y in lg["segs"]):
        _resume(lid)
    return True


def _resume(lid: int):
    """Everything is in: made now when allowed, else at the next quiet hour (a draft the timed job starts)."""
    with SessionLocal() as s:
        c = s.get(Clip, lid)
        now_ok = may_build(c)
        r = s.execute(update(Clip).where(Clip.id == lid, Clip.status == "fetching").values(
            status="rendering" if now_ok else "draft", error=None if now_ok else WAIT_NOTE, fetch_since=None, job_lease=None))
        s.commit()
    if r.rowcount == 1 and now_ok:
        _submit(lid)


# ---------------------------------------------------------------- making the video
def run(cid: int):
    """render.run_render for a compilation: get the footage, make the video, thumbnail, final words, queue it."""
    key = (_tid(), cid)
    if key in _building:
        return
    _building.add(key)
    try:
        _run(cid)
    finally:
        _building.discard(key)


def _fail(cid: int, why: str):
    with SessionLocal() as s:
        s.execute(update(Clip).where(Clip.id == cid, Clip.status.in_(["rendering", "fetching", "draft"]))
                  .values(status="failed", error=why[:900], output_path=None))
        s.commit()
        c = s.get(Clip, cid)
        if c is not None:
            _note_state(c.destination_id, skipped=why, made=cid)
    _status_cache.clear()


def _run(cid: int):
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or c.status in ("uploading", "uploaded", "held"):
            return
        if int((c.kw.get("long") or {}).get("tries") or 0) >= MAX_TRIES:
            s.close()
            _fail(cid, f"Long video stopped after {MAX_TRIES} failed attempts. Press Make one now for a new one.")
            return
        if not may_build(c):  # not now: the single render worker is kept free for Shorts until the quiet hour
            s.execute(update(Clip).where(Clip.id == cid, Clip.status.in_(["draft", "rendering", "failed", "rendered", "queued"]))
                      .values(status="draft", error=WAIT_NOTE, autoqueue=True))
            s.commit()
            return
        res = s.execute(update(Clip).where(Clip.id == cid, Clip.status.notin_(["uploading", "uploaded", "held"]))
                        .values(status="rendering", error=None))
        s.commit()
        if res.rowcount != 1:
            return
    if not allowed():
        _fail(cid, "Long videos are switched off for this account.")
        return
    st = gather(cid)
    if st == "gone":
        return
    if st == "helper":
        with SessionLocal() as s:
            s.execute(update(Clip).where(Clip.id == cid, Clip.status == "rendering")
                      .values(status="fetching", fetch_since=utcnow(), error=None))
            s.commit()
        return
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        p = s.get(Project, c.project_id)
        lg = dict(c.kw["long"])
        d = s.get(Destination, c.destination_id) if c.destination_id else None
        channel = (d.name if d else "") or p.channel or ""
    segs = []
    for x in lg["segs"]:
        if x.get("state") not in ("have", "local") or not x.get("path") or not Path(x["path"]).exists():
            continue
        have = _seconds(Path(x["path"])) - float(x.get("lead") or 0)
        sec = min(float(x.get("sec") or have), have)
        if sec >= CHAPTER_MIN:  # YouTube ignores all chapters when one is shorter than 10 s
            segs.append({**x, "sec": round(sec, 3)})
    if len(segs) < MIN_BUILD:
        _fail(cid, f"Long video not made: only {len(segs)} of {len(lg['segs'])} clips could be fetched "
                   f"(at least {MIN_BUILD} needed). Press Render to try again.")
        return
    for i, x in enumerate(segs):  # renumber the countdown after any left out
        x["num"] = len(segs) - i
    _set_segs(cid, lambda _s, l2: l2.update(tries=int(l2.get("tries") or 0) + 1))  # counted before: a crash counts too
    wd = workdir(cid)
    wd.mkdir(parents=True, exist_ok=True)
    topic = lg.get("topic") or "Best"
    title = title_for(len(segs), topic, [x["name"] for x in reversed(segs)], lg.get("lang") or "en", lg.get("week") or "")
    try:
        info = compose(segs, wd / "out.tmp.mp4", title=title, channel=channel, topic=topic, work=wd / "work")
    except Exception as e:  # noqa: BLE001
        (wd / "out.tmp.mp4").unlink(missing_ok=True)
        with SessionLocal() as s:
            tries = int((s.get(Clip, cid).kw.get("long") or {}).get("tries") or 0)
        _fail(cid, f"Long video could not be made (attempt {tries} of {MAX_TRIES}): " + str(e)[-400:])
        return
    (wd / "out.tmp.mp4").replace(wd / "out.mp4")
    m = meta(segs, info["starts"], topic, channel, lg.get("lang") or "en", lg.get("week") or "", info["duration"])
    words = f"TOP {len(segs)} " + ("STREET FOOD" if topic == "Indian Street Food" else topic.upper())
    thumb, tnote = None, None
    try:
        thumb = make_thumb(cid, segs, words)
    except Exception as e:  # noqa: BLE001  (the upload makes one if this failed: scheduler._ensure_thumb)
        tnote = f"Thumbnail could not be made: {str(e)[:150]}"
    clean_files(cid)  # only out.mp4 + thumb.jpg stay
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        p = s.get(Project, c.project_id)
        if c is None or c.status != "rendering":
            return
        lg2 = dict(c.kw["long"])
        done = {(x["cid"], x["ws"]) for x in segs}
        lg2["segs"] = [{**x, "used": (x["cid"], x["ws"]) in done} for x in lg2["segs"]]
        lg2.update(built=_iso(utcnow()), duration=round(info["duration"], 2), starts=info["starts"],
                   cpu=info.get("cpu"), peak_mb=info.get("peak_mb"), used=[x["cid"] for x in segs])
        c.kw = {**c.kw, "long": lg2}
        c.title = p.title = m["title"]
        c.description = p.description = m["description"]
        c.tags = p.tags = m["tags"]
        c.end = round(info["duration"], 2)
        p.duration = int(info["duration"])
        c.output_path = str(wd / "out.mp4")
        c.thumb_text = words
        if thumb:
            c.thumb_path, c.thumb_note, c.thumb_style = str(thumb), None, "d1"
        elif tnote:
            c.thumb_note = tnote
        c.status = "queued" if c.autoqueue else "rendered"
        c.error = None
        s.commit()
        _note_state(c.destination_id, made=cid, skipped=None, built=_iso(utcnow()))
    _status_cache.clear()
    try:
        from .telegram import esc, notify

        notify(f"🎞 Long video ready: <b>{esc(m['title'])}</b> ({_fmt(info['duration'])}, {len(segs)} clips)")
    except Exception:  # noqa: BLE001
        pass


def clean_files(cid: int):
    """After a build: the segment files, download leftovers and the work files go; out.mp4 + thumb.jpg stay."""
    wd = workdir(cid)
    for name in ("seg", "work"):
        shutil.rmtree(wd / name, ignore_errors=True)
    for f in wd.glob("*.tmp.mp4"):
        f.unlink(missing_ok=True)


def upload_ok(s, c: Clip) -> bool:
    """scheduler._process_queue, right before the upload: the switch is on, and every clip in it is still fine (not
    deleted, removed / rejected / blocked on YouTube, kept private, licence, creator not blocked, quality). Otherwise it
    is made again without those clips (at the quiet hour) — or, with fewer than MIN_BUILD left, it is not uploaded."""
    if not allowed():
        return False
    lg = dict(c.kw["long"])
    bad = {}
    for x in lg.get("segs", []):
        if x.get("state") not in ("have", "local") or x.get("used") is False:
            continue
        sc = s.get(Clip, x["cid"])
        why = problem(sc, s.get(Project, sc.project_id) if sc is not None and sc.project_id else None)
        if not why and x.get("url"):
            from . import strikes

            why = "creator on the never-use list" if strikes.is_blocked(x["url"]) else ""
        if why:
            bad[(x["cid"], x["ws"])] = why
    if not bad:
        return True
    lg["segs"] = [{**x, "state": "dropped", "why": bad[(x["cid"], x["ws"])]} if (x["cid"], x["ws"]) in bad else x
                  for x in lg["segs"]]
    left = [x for x in lg["segs"] if x.get("state") not in OUT_STATES and x.get("used") is not False]
    c.kw = {**c.kw, "long": {**lg, "tries": 0}}
    reasons = ", ".join(sorted(set(bad.values())))
    if len(left) < MIN_BUILD:
        c.status, c.output_path = "failed", None
        c.error = f"Long video not uploaded: {len(bad)} of its clips may not be used any more ({reasons}); fewer than {MIN_BUILD} left."
        s.commit()
        return False
    c.status, c.error = "rendering", f"Made again without {len(bad)} clip(s) that may not be used any more ({reasons})."
    s.commit()
    _submit(c.id)
    return False


# ---------------------------------------------------------------- drawing (Pillow)
def _font(name: str, size: int):
    from PIL import ImageFont

    for f in (FONTS_DIR / name, FONTS_DIR / "NotoSans-Bold.ttf"):
        try:
            return ImageFont.truetype(str(f), int(size))
        except OSError:
            continue
    return ImageFont.load_default()


def _deva(t: str) -> bool:
    return bool(re.search(r"[ऀ-ॿ]", t or ""))


def _fit_text(draw, text: str, font_name: str, size: int, maxw: int, min_size: int = 24):
    while size > min_size:
        f = _font(font_name, size)
        if draw.textlength(text, font=f) <= maxw:
            return f, text
        size -= 2
    f = _font(font_name, min_size)
    while text and draw.textlength(text + "…", font=f) > maxw:
        text = text[:-1]
    return f, (text.rstrip() + "…") if text else text


def _wrap(draw, text: str, font, maxw: int) -> list[str]:
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= maxw or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _grab(path: Path, t: float, lead: float = 0.0):
    from PIL import Image
    import io

    r = subprocess.run([ffmpeg_bin(), "-v", "error", "-ss", f"{max(0.0, lead + t):.2f}", "-i", str(path), "-frames:v", "1",
                        "-f", "image2pipe", "-vcodec", "png", "-"], capture_output=True, timeout=90)
    if r.returncode or not r.stdout:
        return None
    return Image.open(io.BytesIO(r.stdout)).convert("RGB")


def _backdrop(frame):
    """A blurred, darkened full-frame picture (intro / end card background)."""
    from PIL import Image, ImageFilter, ImageOps

    if frame is None:
        img = Image.new("RGB", (W, H), (24, 18, 14))
    else:
        img = ImageOps.fit(frame, (W, H), Image.LANCZOS)
        img = img.resize((W // 8, H // 8), Image.BILINEAR).filter(ImageFilter.GaussianBlur(3)).resize((W, H), Image.BICUBIC)
    shade = Image.new("RGB", (W, H), (0, 0, 0))
    img = Image.blend(img, shade, 0.55)
    # warm vignette from the bottom
    grad = Image.linear_gradient("L").resize((W, H))
    return Image.composite(Image.new("RGB", (W, H), (10, 6, 4)), img, grad.point(lambda v: int(v * 0.55)))


YELLOW, RED, WHITE, INK = (255, 205, 0), (230, 33, 23), (255, 255, 255), (16, 16, 16)


def _pill(draw, box, fill, r):
    draw.rounded_rectangle(box, radius=r, fill=fill)


def intro_card(frame, title: str, channel: str, n: int, topic: str, out: Path) -> Path:
    from PIL import ImageDraw

    img = _backdrop(frame)
    d = ImageDraw.Draw(img)
    ch = plain(channel).upper() or "MY CHANNEL"
    f = _font("NotoSans-Bold.ttf", 44)
    tw = d.textlength(ch, font=f)
    _pill(d, (W / 2 - tw / 2 - 34, 170, W / 2 + tw / 2 + 34, 250), RED, 40)
    d.text((W / 2, 210), ch, font=f, fill=WHITE, anchor="mm")
    big = f"TOP {n}"
    fb = _font("Anton-Regular.ttf", 230)
    d.text((W / 2 + 6, 430 + 6), big, font=fb, fill=(0, 0, 0), anchor="mm")
    d.text((W / 2, 430), big, font=fb, fill=YELLOW, anchor="mm")
    line = (topic.upper() + " MOMENTS") if topic != "Best" else "BEST MOMENTS"
    fl, line = _fit_text(d, line, "Anton-Regular.ttf", 120, W - 240, 60)
    d.text((W / 2 + 4, 640 + 4), line, font=fl, fill=(0, 0, 0), anchor="mm")
    d.text((W / 2, 640), line, font=fl, fill=WHITE, anchor="mm")
    sub = "THIS WEEK  ·  COUNTDOWN TO #1"
    fs = _font("NotoSans-Bold.ttf", 46)
    d.text((W / 2, 780), sub, font=fs, fill=(235, 235, 235), anchor="mm")
    d.rectangle((W / 2 - 160, 840, W / 2 + 160, 848), fill=YELLOW)
    img.save(out)
    return out


def end_card(frame, channel: str, topic: str, out: Path) -> tuple[Path, tuple[int, int]]:
    """The end card picture and where the animated like / subscribe / bell sticker goes (its top-left corner)."""
    from PIL import ImageDraw

    img = _backdrop(frame)
    d = ImageDraw.Draw(img)
    words = (OUTRO["food"] if topic == "Indian Street Food" else OUTRO["other"]).upper()
    f = _font("Anton-Regular.ttf", 120)
    lines = _wrap(d, words, f, W - 260)
    y = 300 - (len(lines) - 1) * 70
    for ln in lines:
        d.text((W / 2 + 5, y + 5), ln, font=f, fill=(0, 0, 0), anchor="mm")
        d.text((W / 2, y), ln, font=f, fill=WHITE, anchor="mm")
        y += 140
    ch = plain(channel) or ""
    if ch:
        fc = _font("NotoSans-Bold.ttf", 54)
        d.text((W / 2, y + 10), ch, font=fc, fill=YELLOW, anchor="mm")
    fn = _font("NotoSans-Bold.ttf", 38)
    d.text((W / 2, H - 120), "New videos every day  ·  Turn on the bell 🔔".replace(" 🔔", ""), font=fn,
           fill=(220, 220, 220), anchor="mm")
    img.save(out)
    return out, (0, int(y + 120))


def lower_third(num: int, name: str, creator: str, out: Path) -> tuple[Path, tuple[int, int]]:
    """Transparent picture of the countdown number badge, the dish and "Credit: <creator>", and where it goes."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    x0, y1 = 70, H - 70
    bh = 170
    y0 = y1 - bh
    badge = f"#{num}"
    fb = _font("Anton-Regular.ttf", 120)
    bw = max(bh, int(d.textlength(badge, font=fb)) + 60)
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle((x0 + 8, y0 + 8, x0 + bw + 8, y1 + 8), radius=24, fill=(0, 0, 0, 120))
    img.alpha_composite(shadow)
    _pill(d, (x0, y0, x0 + bw, y1), YELLOW + (255,), 24)
    d.text((x0 + bw / 2, (y0 + y1) / 2 + 4), badge, font=fb, fill=INK, anchor="mm")
    name = plain(name) or "Street food"
    fname = "NotoSansDevanagari-Bold.ttf" if _deva(name) else "NotoSans-Bold.ttf"
    fn, name = _fit_text(d, name, fname, 66, 1150, 36)
    credit = "Credit: " + (plain(creator) or "the creator")
    fc, credit = _fit_text(d, credit, "NotoSansDevanagari-Bold.ttf" if _deva(credit) else "NotoSans-Bold.ttf", 38, 1150, 26)
    tw = max(d.textlength(name, font=fn), d.textlength(credit, font=fc))
    bx0, bx1 = x0 + bw + 18, x0 + bw + 18 + int(tw) + 70
    box = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(box).rounded_rectangle((bx0, y0, bx1, y1), radius=20, fill=(12, 12, 12, 200))
    img.alpha_composite(box)
    d = ImageDraw.Draw(img)
    d.rectangle((bx0, y0 + 22, bx0 + 8, y1 - 22), fill=YELLOW + (255,))
    d.text((bx0 + 38, y0 + 62), name, font=fn, fill=WHITE + (255,), anchor="lm")
    d.text((bx0 + 38, y0 + 128), credit, font=fc, fill=(210, 210, 210, 255), anchor="lm")
    box = (x0 - 4, y0 - 4, min(W, bx1 + 16), min(H, y1 + 16))  # only the drawn part: ~10x fewer pixels to lay over
    box = (box[0] // 2 * 2, box[1] // 2 * 2, box[2] // 2 * 2, box[3] // 2 * 2)
    img.crop(box).save(out)
    return out, (box[0], box[1])


def make_thumb(cid: int, segs: list[dict], words: str) -> Path:
    """16:9 thumbnail from the #1 segment's best frame, drawn by the thumbnail designer (app/thumbdesign.py)."""
    from PIL import Image

    from . import thumbdesign
    from .faces import face_for

    x = segs[-1]
    src = Path(x["path"])
    lead, sec = float(x.get("lead") or 0), float(x.get("sec") or 10)
    img = None
    try:
        scored = thumbdesign.pick_times(src, lead + sec, avoid=[(0.0, lead)] if lead > 0.5 else ())
        t = thumbdesign.choose_time(scored, lead + sec, 0)
        img = thumbdesign._grab(src, t, None)
    except Exception:  # noqa: BLE001
        img = None
    img = img or _grab(src, sec * 0.4, lead)
    if img is None:
        raise RuntimeError("no frame could be read")
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        did = c.destination_id if c else None
    face, fscale = None, 1.0
    fp = face_for(did)
    if fp:
        from .branding import face_scale

        face, fscale = Image.open(fp).convert("RGBA"), face_scale()
    ws = [w.upper() for w in plain(words).split()][:8]
    wd = workdir(cid)
    return thumbdesign.compose(img, 1280, 720, ws, True, thumbdesign.layout_for(cid), face, fscale, wd, wd / "thumb.jpg")


# ---------------------------------------------------------------- ffmpeg, in small steps
def _has_audio(path: Path) -> bool:
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=60)
    return "Audio:" in r.stderr


def _seconds(path: Path) -> float:
    r = subprocess.run([ffmpeg_bin(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=60)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


def _rss_mb(pid: int) -> float | None:
    """Memory in use by one process (MB), or None when it cannot be read."""
    try:
        import psutil  # optional

        return psutil.Process(pid).memory_info().rss / 2 ** 20
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        return None
    try:
        if os.name == "posix":
            with open(f"/proc/{pid}/status") as f:
                for ln in f:
                    if ln.startswith("VmRSS:"):
                        return int(ln.split()[1]) / 1024
            return None
        r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=10)
        m = re.search(r'"([\d,.\s]+) K"', r.stdout)
        return int(re.sub(r"\D", "", m.group(1))) / 1024 if m else None
    except Exception:  # noqa: BLE001
        return None


def _ff(args: list, stats: dict, timeout: int = 3600):
    """Run one ffmpeg step (low priority on the server), adding its CPU seconds and peak memory to `stats`."""
    cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-nostats", "-benchmark", "-filter_complex_threads", "1"] + args
    if os.name == "posix" and shutil.which("nice"):
        cmd = ["nice", "-n", "15"] + cmd
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    peak, box = 0.0, {}

    def watch():
        nonlocal peak
        while p.poll() is None:
            v = _rss_mb(p.pid)
            if v:
                peak = max(peak, v)
            time.sleep(0.5)
    w = threading.Thread(target=watch, daemon=True)
    if os.name == "posix":  # elsewhere ffmpeg's own -benchmark maxrss is used (no extra process per look)
        w.start()
    try:
        box["err"] = p.communicate(timeout=timeout)[1] or ""
    except subprocess.TimeoutExpired:
        p.kill()
        raise RuntimeError("ffmpeg took too long")
    if w.is_alive():
        w.join(2)
    err = box["err"]
    if p.returncode != 0:
        lines = [ln for ln in err.splitlines() if "rror" in ln or "nvalid" in ln or "No such" in ln]
        raise RuntimeError("ffmpeg: " + (" | ".join(lines) or err)[-600:])
    m = re.search(r"bench: utime=([\d.]+)s stime=([\d.]+)s", err)
    if m:
        stats["cpu"] = stats.get("cpu", 0.0) + float(m.group(1)) + float(m.group(2))
    m = re.search(r"maxrss=(\d+)KiB", err)  # ffmpeg's own peak (where the system reports it)
    if m:
        peak = max(peak, int(m.group(1)) / 1024)
    stats["peak_mb"] = max(stats.get("peak_mb", 0.0), peak)


def _enc() -> list:
    """The same video settings for every piece (so they join without encoding again), sound kept as PCM until the end."""
    return ["-c:v", "libx264", "-preset", PRESET, "-crf", CRF, "-pix_fmt", "yuv420p", "-r", str(FPS), "-g", str(FPS * 2),
            "-threads", str(THREADS), "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", "-video_track_timescale", "15360"]


def _hold(sec: float, fmt: str) -> str:
    """A picture read once and repeated (no decode per frame)."""
    return f"format={fmt},loop=loop={int(round(sec * FPS)) - 1}:size=1:start=0,settb=1/{FPS},setpts=N,setsar=1"


def compose(segs: list[dict], out: Path, *, title: str, channel: str, topic: str, work: Path) -> dict:
    """The whole video: one encode per piece (intro, each segment with its lower-third, end card) into an intermediate
    file, then the pieces joined without encoding again and the sound encoded once (peak memory = one piece).
    segs (play order): {path, lead, sec, num, name, creator}. Returns {"duration", "starts", "cpu", "peak_mb"}."""
    from .ingest import video_size

    work.mkdir(parents=True, exist_ok=True)
    parts = []
    for i, x in enumerate(segs):
        p = Path(x["path"])
        have = max(0.0, _seconds(p) - float(x.get("lead") or 0))
        sec = min(float(x.get("sec") or have), have) if have > 0 else float(x.get("sec") or 0)
        if sec < 3:
            continue
        wh = video_size(p) or (W, H)
        lt, ltxy = lower_third(x["num"], x["name"], x["creator"], work / f"lt_{i}.png")
        parts.append({**x, "sec": round(sec, 3), "audio": _has_audio(p), "wide": abs(wh[0] / max(1, wh[1]) - W / H) < 0.06,
                      "lt": str(lt), "ltxy": ltxy})
    if not parts:
        raise RuntimeError("no usable footage")
    first, last = parts[-1], parts[0]  # #1 for the intro, the opening for the end card: two different pictures
    intro = intro_card(_grab(Path(first["path"]), first["sec"] * 0.4, float(first.get("lead") or 0)), title, channel,
                       len(parts), topic, work / "intro.png")
    endp, (_ex, ey) = end_card(_grab(Path(last["path"]), last["sec"] * 0.5, float(last.get("lead") or 0)), channel, topic,
                               work / "end.png")
    sticker = None
    try:
        from . import subscribe_anim

        sticker = subscribe_anim.build(150)
        sw = subscribe_anim.geometry(150)["canvas"][0]
    except Exception as e:  # noqa: BLE001  (the end card is still made without the animation)
        sticker = None
        log.info("long video: sticker: %s", str(e)[:150])
    stats, pieces = {}, []
    t0 = time.time()
    norm = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    # the intro
    piece = work / "p000.mov"
    _ff(["-framerate", str(FPS), "-i", str(intro), "-filter_complex",
         f"[0:v]{_hold(INTRO_S, 'yuv420p')},fade=t=in:st=0:d=0.3,fade=t=out:st={INTRO_S - 0.35:.2f}:d=0.35[v];"
         f"anullsrc=r=48000:cl=stereo,atrim=0:{INTRO_S}[a]", "-map", "[v]", "-map", "[a]", *_enc(), "-t", f"{INTRO_S}",
         str(piece)], stats)
    pieces.append(piece)
    bw, bh = W // 4, H // 4
    for i, x in enumerate(parts):
        d = x["sec"]
        lt_end = min(d - 0.4, 7.4)
        lx, ly = x["ltxy"]
        fc = []
        if x["wide"]:  # a 16:9 source (the usual YouTube section): the whole picture, no blurred fill needed
            fc.append(f"[0:v]setpts=PTS-STARTPTS,fps={FPS},trim=duration={d:.3f},scale={W}:{H}:"
                      f"force_original_aspect_ratio=decrease:force_divisible_by=2,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2,setsar=1[c]")
        else:  # any other shape: the whole picture on a blurred copy of itself (as render.build_filter "full")
            fc.append(f"[0:v]setpts=PTS-STARTPTS,fps={FPS},trim=duration={d:.3f},split=2[b][f]")
            fc.append(f"[b]scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=fast_bilinear,crop={bw}:{bh},"
                      f"boxblur=8:2,eq=brightness=-0.10:saturation=1.15,scale={W}:{H}:flags=fast_bilinear[bg]")
            fc.append(f"[f]scale={W}:{H}:force_original_aspect_ratio=decrease:force_divisible_by=2[fg]")
            fc.append("[bg][fg]overlay=(W-w)/2:(H-h)/2[c]")
        fc.append(f"[1:v]{_hold(max(1.0, lt_end), 'yuva420p')},fade=t=in:st=0.5:d=0.4:alpha=1,"
                  f"fade=t=out:st={max(1.0, lt_end - 0.5):.2f}:d=0.5:alpha=1[l]")
        fc.append(f"[c][l]overlay=x='{lx}-if(lt(t,0.5),60,60-min(1,(t-0.5)/0.4)*60)':y={ly}:eof_action=pass:format=auto,"
                  f"format=yuv420p,setsar=1,fade=t=in:st=0:d=0.25,fade=t=out:st={d - 0.3:.3f}:d=0.3[v]")
        # the sound first, on its own (loudnorm looks 3 s ahead: done together with the picture, ffmpeg would hold
        # ~3 s of full-size frames in memory while it waits)
        wav = work / f"a{i + 1:03d}.wav"
        if x["audio"]:
            _ff(["-ss", f"{float(x.get('lead') or 0):.3f}", "-t", f"{d:.3f}", "-i", str(x["path"]), "-vn", "-af",
                 f"asetpts=PTS-STARTPTS,{norm},loudnorm=I=-16:TP=-1.5:LRA=11,{norm},apad,atrim=0:{d:.3f},"
                 f"afade=t=in:d=0.2,afade=t=out:st={d - 0.3:.3f}:d=0.3", "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                 str(wav)], stats)
        else:
            _ff(["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo", "-t", f"{d:.3f}", "-c:a", "pcm_s16le", str(wav)], stats)
        piece = work / f"p{i + 1:03d}.mov"
        _ff(["-threads", str(THREADS), "-ss", f"{float(x.get('lead') or 0):.3f}", "-t", f"{d:.3f}", "-i", str(x["path"]),
             "-framerate", str(FPS), "-i", x["lt"], "-i", str(wav), "-filter_complex", ";".join(fc), "-map", "[v]",
             "-map", "2:a", *_enc(), "-t", f"{d:.3f}", str(piece)], stats)
        wav.unlink(missing_ok=True)
        pieces.append(piece)
    # the end card (+ the animated like / subscribe / bell)
    piece = work / "p999.mov"
    args = ["-framerate", str(FPS), "-i", str(endp)]
    endv = f"[0:v]{_hold(END_S, 'yuv420p')}"
    if sticker:
        args += ["-i", str(sticker)]
        fc = (f"{endv}[eb];[1:v]format=yuva420p,setpts=PTS-STARTPTS+0.6/TB[st];"
              f"[eb][st]overlay=x={(W - sw) // 2}:y={ey}:eof_action=pass:format=auto,format=yuv420p,"
              f"fade=t=in:st=0:d=0.3,fade=t=out:st={END_S - 0.5:.2f}:d=0.5[v]")
    else:
        fc = f"{endv},fade=t=in:st=0:d=0.3,fade=t=out:st={END_S - 0.5:.2f}:d=0.5[v]"
    fc += f";anullsrc=r=48000:cl=stereo,atrim=0:{END_S}[a]"
    _ff(args + ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", *_enc(), "-t", f"{END_S}", str(piece)], stats)
    pieces.append(piece)
    # joined without encoding the picture again; the sound encoded once (AAC)
    lst = work / "pieces.txt"
    lst.write_text("".join(f"file '{q.as_posix()}'\n" for q in pieces), encoding="utf-8")
    _ff(["-f", "concat", "-safe", "0", "-i", str(lst), "-map", "0:v", "-map", "0:a", "-c:v", "copy",
         "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart", str(out)], stats)
    lens = [_seconds(q) for q in pieces]
    starts, t = [], lens[0]
    for ln in lens[1:-1]:
        starts.append(round(t, 2))
        t += ln
    total = _seconds(out) or (t + lens[-1])
    for q in pieces + [lst]:
        q.unlink(missing_ok=True)
    return {"duration": round(total, 2), "starts": starts, "cpu": round(stats.get("cpu", 0.0), 1) if stats.get("cpu") else None,
            "peak_mb": round(stats.get("peak_mb", 0.0)) or None, "wall": round(time.time() - t0, 1), "parts": len(parts)}


# ---------------------------------------------------------------- the timed job and the card
def _worker_idle() -> bool:
    try:
        from . import jobs

        with jobs._rlock:
            return not any(n > 0 for n in jobs._queued.values())
    except Exception:  # noqa: BLE001
        return True


def _clean_segs(now: datetime):
    """Segment files of compilations that are on YouTube, made, or failed a week ago are not needed any more."""
    with SessionLocal() as s:
        for c in compilations(s):
            seg = workdir(c.id) / "seg"
            if seg.exists() and (c.status in ("uploaded", "queued", "rendered")
                                 or (c.status == "failed" and (c.created_at or now) < now - timedelta(days=7))):
                clean_files(c.id)


def _check_fetching(now: datetime):
    """Compilations waiting for the helper PC: once nothing is wanted any more, or after FETCH_MAX, they go on."""
    with SessionLocal() as s:
        todo = []
        for c in s.query(Clip).filter(Clip.status == "fetching").all():
            if not is_long(c):
                continue
            lg = c.kw["long"]
            since = _dt(lg.get("fetch_since")) or c.fetch_since or now
            late = now - since > FETCH_MAX
            if late or not any(x.get("state") == "want" for x in lg.get("segs", [])):
                todo.append((c.id, late))
    for cid, late in todo:
        if late:
            def drop(segs, lg):
                for y in segs:
                    if y.get("state") == "want":
                        y["state"] = "late"
            _set_segs(cid, drop)
        _resume(cid)


def long_due(now: datetime | None = None) -> dict:
    """Timed job (every 30 min, per account, while the Super Admin switch is on)."""
    now = now or utcnow()
    cfg = settings()
    if not cfg["on"]:
        cancel_waiting("Cancelled: long videos were switched off.")
        return {"off": True}
    try:
        _check_fetching(now)
        _clean_segs(now)
    except Exception:  # noqa: BLE001
        log.exception("long video: housekeeping")
    with SessionLocal() as s:
        drafts = [c for c in s.query(Clip).filter(Clip.status == "draft", Clip.autoqueue.is_(True)).order_by(Clip.publish_at)
                  if is_long(c)]
        urgent = [c.id for c in drafts if c.publish_at and c.publish_at - now < URGENT]
        waiting = [c.id for c in drafts]
    if urgent:  # its publish time is close: made now, whatever the hour
        _submit(urgent[0])
        return {"started": urgent[0], "why": "urgent"}
    if not quiet(now):
        return {"wait": "not a quiet hour"}
    if not _worker_idle():
        return {"wait": "the render worker is busy"}
    if waiting:  # one at a time, earliest publish time first
        _submit(waiting[0])
        return {"started": waiting[0]}
    st = _load(STATE_KEY)
    with SessionLocal() as s:
        dests = [d.id for d in s.query(Destination).filter(Destination.paused.isnot(True)).order_by(Destination.id)]
        plans = []
        for did in dests:
            t = next_target(s, did, cfg, now, BUILD_AHEAD)
            if t is None:
                continue
            prev = st.get(str(did)) or {}
            if prev.get("skipped") and prev.get("target") == _iso(t) and (_dt(prev.get("tried")) or now) > now - RETRY_SKIPPED:
                continue  # skipped for this day lately: tried again after RETRY_SKIPPED
            plans.append((did, t))
    for did, t in plans:
        res = make(did, t, cfg, "timed")
        if res.get("cid"):
            return res  # one at a time
    return {"none": True}


due = long_due  # (the timed job's name in scheduler.JOB_STATE is "long_due")


def make_now(dest_id: int | None = None) -> dict:
    """ "Make one now": the next free publish day of the account's plan (up to two weeks ahead). It is planned at once
    and made at the next quiet hour (at once when its publish time is less than 12 h away)."""
    cfg = settings()
    now = utcnow()
    with SessionLocal() as s:
        from .db import main_destination

        d = s.get(Destination, dest_id) if dest_id else main_destination(s)
        if d is None:
            return {"skipped": "Connect a YouTube channel first."}
        busy = [c for c in compilations(s, d.id) if c.status in ("rendering", "fetching") or
                (c.status == "draft" and c.autoqueue)]
        if busy:
            return {"skipped": f"A long video is already waiting to be made (#{busy[0].id})."}
        t = next_target(s, d.id, cfg, now, NOW_AHEAD, include_failed=False)
        did = d.id
    if t is None:
        return {"skipped": "Every long-video day of the next two weeks already has one."}
    return make(did, t, cfg, "now")


def _good_count(s, did: int, now: datetime) -> tuple[int, dict]:
    """How many good clips a channel has now (cached STATUS_TTL: the card must not run the whole check on every load)."""
    key = (_tid(), did)
    hit = _status_cache.get(key)
    if hit and time.time() - hit[0] < STATUS_TTL:
        return hit[1], hit[2]
    good, left = candidates(s, did, now)
    _status_cache[key] = (time.time(), len(good), left)
    return len(good), left


def status() -> dict:
    cfg = settings()
    now = utcnow()
    st = _load(STATE_KEY)
    out = {**cfg, "allowed": allowed(), "days": [DAYS[d] for d in days_for(cfg)], "channels": []}
    with SessionLocal() as s:
        for d in s.query(Destination).order_by(Destination.id):
            mine = compilations(s, d.id)
            last = mine[-1] if mine else None
            nxt = next_target(s, d.id, cfg, now, NOW_AHEAD)
            good, left = _good_count(s, d.id, now)
            row = {"id": d.id, "name": d.name, "good": good, "need": MIN_CLIPS,
                   "next_due": _iso(nxt), "state": st.get(str(d.id)) or {}}
            if last is not None:
                row["last"] = {"id": last.id, "title": last.title, "status": last.status, "publish_at": _iso(last.publish_at),
                               "made": (last.kw or {}).get("long", {}).get("built"), "error": last.error,
                               "youtube_id": last.youtube_id,
                               "minutes": round(((last.kw or {}).get("long", {}).get("duration") or 0) / 60, 1)}
            if good < MIN_CLIPS:
                row["why"] = f"only {good} good clips (at least {MIN_CLIPS} needed)" + (
                    ". Left out: " + ", ".join(f"{v} {k}" for k, v in sorted(left.items(), key=lambda kv: -kv[1])[:3]) if left else "")
            out["channels"].append(row)
    return out


def router():
    from fastapi import APIRouter, HTTPException
    from pydantic import BaseModel

    r = APIRouter()

    class LongIn(BaseModel):
        on: bool | None = None
        per_week: int | None = None
        day: int | None = None
        hour: int | None = None
        min_minutes: int | None = None

    class NowIn(BaseModel):
        dest_id: int | None = None

    @r.get("/api/settings/long-video")
    def long_get():
        return status()

    @r.post("/api/settings/long-video")
    def long_set(body: LongIn):
        save(**body.model_dump())
        return status()

    @r.post("/api/long-video/now")
    def long_now(body: NowIn | None = None):
        from . import acl

        acl.need("clips.create")  # the address needs "videos.long"; making a video needs this one too
        if not settings()["on"]:
            raise HTTPException(409, "Switch long videos on first.")
        res = make_now(body.dest_id if body else None)
        if res.get("skipped"):
            raise HTTPException(409, res["skipped"])
        return {**res, "status": status()}

    return r
