"""Cinematic food films: narrated story films made by themselves (Shorts 9:16 and long 16:9) for a food channel.

Built on the cinematic-skill engine (vendor/cinematic_film, MIT): real photos from Wikimedia Commons on a cork board,
one continuous camera move, stamps / highlighter labels / years / India map pins landing on the spoken word,
synthesised sound effects, burned-in captions. No paid service anywhere.

* The SERVER only plans and stores (this file): it picks a topic (seeded Indian food stories + dishes in the trending
  keywords, never the same topic within REPEAT_DAYS), finds the publish day (YouTube's quota day = the Pacific day;
  never more than quota.capacity() videos a day; it takes one Short's place like the long video, via longvideo.place)
  and creates the Clip + Project (Project.mode "film", Clip.kw["film"], status "draft", no error) that waits for the
  helper PC.
* The HELPER PC makes it (job type "film", worker/film_maker.py): local AI script (Ollama) or the checked fallback,
  photos, edge-tts voice, scene, automatic draft review (empty opener / ending / structure; one new script if it
  fails), sound, render. It only gets film jobs when it says it can (header x-worker-film: "1"; else "0:<why>", shown on
  the card). One film at a time per account; a lease of LEASE; MAX_TRIES tries; a film not made GIVE_UP before its
  publish time gives its day back.
* Delivery (POST /api/worker/film/<clip>): the mp4 + meta (script, beat table, photo credits). The server re-checks
  every photo's licence (non-free = refused), writes the title (hook style), the description (story + every photo
  credit) and tags, then finishes it like any clip: render.run_render -> run() here -> thumbnail designer, the like &
  subscribe sticker (kept), no Shorts cover, no title band, no reminder, no creator credit (own content) -> queued.
* Story rules (from the "animated short film" skill): one-sentence story goal -> obstacle -> response -> payoff,
  causal beats, the hook at 0.0 s, the last 2-3 s a payoff + final wide composition; the structure rotates (never the
  same twice in a row). GET /api/films/<clip>/story gives the beat table and, optionally, painterly image / video
  prompts to paste into any free tool by hand (text only, nothing is sent anywhere).
* Switch: Super Admin "videos.films" (app/acl.py, default on). Account setting "films" {on, shorts_per_week 0-7,
  long_per_month 0-4, lang auto|en|hinglish, voice, dest_id, hour, long_hour}: on by default for the owner's copy, off
  for customers until they switch it on.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import update

from . import film_plan as fp
from .config import DATA_DIR, ffmpeg_bin
from .db import Clip, Destination, Project, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)

PERM = "videos.films"
KEY = "films"
STATE_KEY = "films_state"  # {"last_structure", "last": {...}, "helper": {"v", "at"}}
TOPICS_KEY = "films_topics"  # [{"topic", "dish", "at", "cid"}]
MODE = "film"
IST = timezone(timedelta(hours=5, minutes=30))
DEFAULTS = {"on": True, "shorts_per_week": 3, "per_day": 2, "long_per_month": 2, "lang": "auto", "voice": "", "dest_id": 0,
            "hour": 19, "hour2": 13, "long_hour": 12, "ask_typed": True, "ask_auto": False, "voice_mode": "alternate"}
QUEUE_KEY = "films_queue"  # the owner's upcoming topics, in order (used before any automatic topic)
DAY_BUDGET_S = int(os.getenv("FILMS_DAY_BUDGET_S") or 5 * 3600)  # helper time a day for films (voice + footage + render)
# The owner's two saved voices (OmniVoice, D:\voicestudio on the owner's PC). The weights are CC-BY-NC: allowed only for
# the owner's own, non-monetised channel. Never offered to a customer's copy, never in the helper's update ZIP; a helper
# without D:\voicestudio (every customer's) keeps edge-tts. omni_allowed() is the one gate; helper_jobs re-checks it.
OMNI_VOICES = ("male_deep", "female_sweet")
REPEAT_DAYS = 90
BUILD_AHEAD = timedelta(days=3)  # planned at most this long before its publish time
MIN_AHEAD = timedelta(hours=8)  # ...and at least this long (the helper needs time)
NOW_AHEAD = timedelta(days=14)
LEASE = timedelta(minutes=45)  # renewed on every poll while the helper says "busy:<clip>" (a long film takes hours)
MAX_TRIES = 3
GIVE_UP = timedelta(hours=2)
LATE_DAYS = 7
HELPER_FRESH = timedelta(minutes=30)
WAITING = ("wanted", "making")  # waiting for the helper to make the video
STORY = ("story_wanted", "story_making")  # waiting for the helper to write the story + find photos (shown before making)
OPEN = STORY + ("review",) + WAITING  # not made yet
STAGES = {"story_wanted": "waiting for the helper PC to write the story", "story_making": "writing the story",
          "review": "story ready — check it and press Make video", "wanted": "waiting for the helper PC",
          "making": "being made on the helper PC", "made": "made", "approve": "made — watch it, then Upload or Discard",
          "failed": "failed", "cancelled": "cancelled", "discarded": "discarded",
          "no_footage": "not made: not enough footage of the dish"}
_lock = threading.RLock()


# ---------------------------------------------------------------- settings
def _default_on() -> bool:
    try:
        from . import tenant

        return tenant.current() == tenant.OWNER
    except Exception:  # noqa: BLE001
        return True


def _load(key: str, default):
    try:
        v = json.loads(get_setting(key) or "null")
    except (TypeError, ValueError):
        v = None
    return v if isinstance(v, type(default)) else default


def clean(v: dict) -> dict:
    def num(x, lo, hi, d):
        try:
            return min(hi, max(lo, int(x)))
        except (TypeError, ValueError):
            return d
    from .tts import VOICES

    voice = v.get("voice") if v.get("voice") in VOICES else ""
    return {"on": bool(v.get("on", True)), "shorts_per_week": num(v.get("shorts_per_week"), 0, 7, 3),
            "long_per_month": num(v.get("long_per_month"), 0, 4, 2),
            "lang": v.get("lang") if v.get("lang") in ("auto", "en", "hinglish", "hi") else "auto", "voice": voice,
            "dest_id": num(v.get("dest_id"), 0, 10 ** 9, 0), "hour": num(v.get("hour"), 0, 23, 19),
            "long_hour": num(v.get("long_hour"), 0, 23, 12), "ask_typed": bool(v.get("ask_typed", True)),
            "ask_auto": bool(v.get("ask_auto", False)), "per_day": num(v.get("per_day"), 0, 2, 2),
            "hour2": num(v.get("hour2"), 0, 23, 13),
            "voice_mode": v.get("voice_mode") if v.get("voice_mode") in ("alternate", "edge") + OMNI_VOICES else "alternate"}


def settings() -> dict:
    v = _load(KEY, {})
    out = {**DEFAULTS, "on": _default_on(), "lang": "hi" if _default_on() else "auto",  # the owner's films are Hindi
           "per_day": 2 if _default_on() else 1}
    out.update({k: v[k] for k in DEFAULTS if k in v})
    return clean(out)


def save(**kw) -> dict:
    cur = settings()
    cur.update({k: v for k, v in kw.items() if k in DEFAULTS and v is not None})
    cur = clean(cur)
    set_setting(KEY, json.dumps(cur))
    if not cur["on"]:
        cancel_waiting("Cancelled: cinematic films were switched off.")
    return cur


def allowed() -> bool:
    try:
        from . import acl

        return acl.feature(PERM)
    except Exception:  # noqa: BLE001
        return True


def _state() -> dict:
    return _load(STATE_KEY, {})


def _note(**kw):
    with _lock:
        st = _state()
        st.update(kw)
        set_setting(STATE_KEY, json.dumps(st))


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() + "Z" if t else None


def _dt(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).rstrip("Z")) if v else None
    except ValueError:
        return None


def is_film(c) -> bool:
    return bool(isinstance(getattr(c, "kw", None), dict) and c.kw.get("film"))


def films(s, dest_id: int | None = None) -> list:
    q = s.query(Clip).join(Project, Project.id == Clip.project_id).filter(Project.mode == MODE)
    if dest_id is not None:
        q = q.filter(Clip.destination_id == dest_id)
    return [c for c in q.order_by(Clip.id).all() if is_film(c)]


def dest_for(s, cfg: dict) -> int | None:
    if cfg.get("dest_id") and s.get(Destination, cfg["dest_id"]):
        return cfg["dest_id"]
    rows = s.query(Destination).order_by(Destination.id).all()
    if not rows:
        return None
    from .longvideo import _food

    for d in rows:
        if _food(s, d.id):
            return d.id
    return rows[0].id


def lang_for(s, did: int, cfg: dict) -> str:
    if cfg["lang"] in fp.LANGS:
        return cfg["lang"]
    d = s.get(Destination, did)
    return "hi" if d is not None and d.title_lang in ("hinglish", "hi") else "en"  # Roman Hindi is mispronounced


# ---------------------------------------------------------------- when
def targets(cfg: dict, fmt: str, now: datetime, until: timedelta, ahead: timedelta = MIN_AHEAD) -> list[datetime]:
    """Publish times (naive UTC) of films of this format between now + ahead and now + until."""
    loc = now.replace(tzinfo=timezone.utc).astimezone(IST)
    out = []
    if fmt == "short":  # 0, 1 or 2 story Shorts every day (capped by the helper's daily time: per_day_now)
        n = per_day_now(cfg)[0]
        hours = [] if n <= 0 else [cfg["hour"]] if n == 1 else sorted({cfg["hour2"], cfg["hour"]})
        for k in range(until.days + 9):
            for hour in hours:
                out.append((loc + timedelta(days=k)).replace(hour=hour, minute=0, second=0, microsecond=0))
    else:
        m = cfg["long_per_month"]
        mdays = sorted({int(round(1 + (k + 0.5) * 28 / m)) for k in range(m)}) if m else []
        for k in range(until.days + 9):
            day = (loc + timedelta(days=k)).replace(hour=cfg["long_hour"], minute=0, second=0, microsecond=0)
            if day.day in mdays:
                out.append(day)
    res = []
    for d in out:
        t = d.astimezone(timezone.utc).replace(tzinfo=None)
        if now + ahead <= t <= now + until:
            res.append(t)
    return res


def per_day_now(cfg: dict) -> tuple[int, str]:
    """(story Shorts a day that fit, why fewer): the owner's setting, capped by the helper PC's daily time for films
    (DAY_BUDGET_S) measured on the last three films (voice + footage + render; the weekly long video and the re-makes are
    made on the server, not on the PC)."""
    n = int(cfg.get("per_day", 0))
    if n <= 0:
        return 0, ""
    try:
        with SessionLocal() as s:
            done = [float(c.kw["film"]["total_s"]) for c in films(s) if c.kw["film"].get("total_s")][-3:]
    except Exception:  # noqa: BLE001
        done = []
    if not done:
        return n, ""
    avg = sum(done) / len(done)
    fit = max(1, int(DAY_BUDGET_S // max(1.0, avg)))
    if fit < n:
        return fit, (f"{n} a day do not fit: a film takes about {round(avg / 60)} min on the helper PC "
                     f"({round(DAY_BUDGET_S / 3600, 1)} h a day for films), so {fit} a day")
    return n, ""


def ist_day(t: datetime):
    """The India day of a naive-UTC time (films are planned by India days: 13:00 and 19:00 IST)."""
    return t.replace(tzinfo=timezone.utc).astimezone(IST).date()


def place(s, dest_id: int, target: datetime, fmt: str = "short", per_day: int = 1) -> dict:
    """The publish slot: longvideo.place (the Pacific day keeps quota.capacity(); a Short of that day moves to the end
    of its line when the day is full; never two videos in one minute). A story Short: at most per_day story Shorts on
    one INDIA day (13:00 and 19:00 IST of one India day fall on two different Pacific days, and 13:00 IST of the next
    day on the same Pacific day as 19:00 IST: counting by Pacific day halved "2 a day"); it may share the weekly long
    video's day. A 16:9 film is the day's long video (longvideo.place: never two on one Pacific day)."""
    from . import longvideo

    long_fmt = fmt == "long"
    for k in range(LATE_DAYS + 1):
        res = longvideo.place(s, dest_id, target + timedelta(days=k), long=long_fmt)
        if res.get("skipped"):
            return res
        if long_fmt:
            res["late_days"] = res.get("late_days", 0) + k
            return res
        day = ist_day(res["slot"])
        same = [c for c in films(s) if c.id and c.publish_at and c.status != "failed" and not is_long_film(c)
                and ist_day(c.publish_at) == day]
        if len(same) < max(1, int(per_day)) and not any(abs((c.publish_at - res["slot"]).total_seconds()) < 60 for c in same):
            res["late_days"] = res.get("late_days", 0) + k
            return res
        s.rollback()
    return {"skipped": "every day of the next week already has its story films"}


# ---------------------------------------------------------------- topics
def used_topics(now: datetime) -> list[dict]:
    rows = _load(TOPICS_KEY, [])
    since = now - timedelta(days=REPEAT_DAYS)
    return [r for r in rows if isinstance(r, dict) and (_dt(r.get("at")) or now) >= since]


def _trending_dishes() -> list[str]:
    try:
        from .keywords import trending_now

        counts = {}
        for it in trending_now().get("items") or []:
            d = fp.dish_of(it.get("title", "") + " " + " ".join(it.get("tags") or []))
            if d:
                counts[d] = counts.get(d, 0) + 1
        return [d for d, _n in sorted(counts.items(), key=lambda kv: -kv[1])]
    except Exception:  # noqa: BLE001
        return []


def default_queue() -> list[str]:
    """The owner's copy starts with the ten checked Hindi street food and sweet stories (app/film_seeds_hi.py)."""
    from .film_seeds_hi import HI_ORDER, HI_SEEDS

    return [HI_SEEDS[k]["topic"] for k in HI_ORDER] if _default_on() else []


def queue() -> list[str]:
    v = get_setting(QUEUE_KEY)
    if v is None:
        return default_queue()
    try:
        q = json.loads(v)
    except ValueError:
        return []
    return [str(x)[:120] for x in q if isinstance(x, str) and x.strip()][:50] if isinstance(q, list) else []


def queue_edit(action: str, topic: str = "", index: int = -1) -> list[str]:
    q = queue()
    topic = re.sub(r"\s+", " ", topic or "").strip()[:120]
    if action == "add":
        if len(topic) < 3:
            raise ValueError("Type a food topic of 3-120 characters.")
        if len(q) >= 50:
            raise ValueError("The queue holds 50 topics at most.")
        q.append(topic)
    elif action in ("remove", "up", "down"):
        if not 0 <= index < len(q):
            raise ValueError("No such topic in the queue.")
        if action == "remove":
            q.pop(index)
        elif action == "up" and index > 0:
            q[index - 1], q[index] = q[index], q[index - 1]
        elif action == "down" and index < len(q) - 1:
            q[index + 1], q[index] = q[index], q[index + 1]
    else:
        raise ValueError("action: add, remove, up or down")
    set_setting(QUEUE_KEY, json.dumps(q, ensure_ascii=False))
    return q


def _take_from_queue(topic: str):
    q = queue()
    if topic in q:
        q.remove(topic)
        set_setting(QUEUE_KEY, json.dumps(q, ensure_ascii=False))


def _blocked_prof(dest_id: int | None) -> dict | None:
    """The channel's blocked words (growth2: niche_guard, switch niche.guard) in the form niche_guard.blocked_hit reads."""
    if dest_id is None:
        return None
    try:
        from . import niche_guard

        if not niche_guard.enabled():
            return None
        b = niche_guard._blocked_stems(niche_guard.get_blocked(dest_id))
        return {"blocked": b} if b else None
    except Exception:  # noqa: BLE001
        return None


def blocked_word(dest_id: int | None, title: str, tags=None, prof: dict | None = None) -> str:
    """The blocked word / phrase of this channel in a film topic (its words and its dish), or a footage source's title
    and tags; '' = none. The same whole-word rule as the clips (niche_guard.blocked_hit)."""
    prof = prof if prof is not None else _blocked_prof(dest_id)
    if not prof:
        return ""
    from .niche_guard import blocked_hit

    return blocked_hit(prof, title, list(tags or []))


def blocked_words_text(dest_id: int | None) -> str:
    """The blocked phrases as typed (for the helper: Commons photos and videos named with one are never used)."""
    try:
        from . import niche_guard

        return niche_guard.get_blocked(dest_id) if dest_id is not None and niche_guard.enabled() else ""
    except Exception:  # noqa: BLE001
        return ""


def pick_topic(now: datetime, avoid: set | None = None, dest_id: int | None = None) -> dict | None:
    """{"topic", "dish", "why"}: the owner's queue first (in order), then a trending dish, the seeded stories, other
    dishes; an automatic topic is never one used in the last REPEAT_DAYS days (by topic and by dish), and never one
    about a word the channel blocked ("Never post videos about": the topic's words or its dish)."""
    if dest_id is None:
        with SessionLocal() as s:
            dest_id = dest_for(s, settings())
    prof = _blocked_prof(dest_id)

    def blocked(t, d) -> bool:
        return bool(prof) and bool(blocked_word(dest_id, t, [d] if d else [], prof))

    for q in queue():
        if fp.norm_topic(q) not in {fp.norm_topic(x) for x in (avoid or set())} and not blocked(q, fp.dish_of(q)):
            return {"topic": q, "dish": fp.dish_of(q), "why": "your queue"}
    used = used_topics(now)
    bad_t = {fp.norm_topic(r.get("topic")) for r in used} | {fp.norm_topic(x) for x in (avoid or set())}
    bad_d = {r.get("dish") for r in used if r.get("dish")}
    for d in _trending_dishes():
        t = fp.topic_for_dish(d)
        if d not in bad_d and fp.norm_topic(t) not in bad_t and not blocked(t, d):
            return {"topic": t, "dish": d, "why": "trending"}
    for sd in fp.SEEDS:
        if sd["dish"] not in bad_d and fp.norm_topic(sd["topic"]) not in bad_t and not blocked(sd["topic"], sd["dish"]):
            return {"topic": sd["topic"], "dish": sd["dish"], "why": "seeded story"}
    for d in fp.DISHES:
        t = fp.topic_for_dish(d)
        if d not in bad_d and fp.norm_topic(t) not in bad_t and not blocked(t, d):
            return {"topic": t, "dish": d, "why": "dish list"}
    return None


def _remember_topic(topic: str, dish: str, cid: int, now: datetime):
    with _lock:
        rows = [r for r in _load(TOPICS_KEY, []) if isinstance(r, dict)
                and (_dt(r.get("at")) or now) >= now - timedelta(days=REPEAT_DAYS + 30)]
        rows.append({"topic": topic, "dish": dish, "at": _iso(now), "cid": cid})
        set_setting(TOPICS_KEY, json.dumps(rows[-400:]))


# ---------------------------------------------------------------- planning (rows)
def _frames_for(s, dest_id: int, dish: str) -> list[dict]:
    """Up to 4 of the channel's own licensed clips (CC BY / the creator's permission) whose video is on the server:
    a frame of each is the helper's fallback picture when Commons has too few photos (credited like the clip)."""
    from .longvideo import _licensed, problem
    from .metadata import LICENSE_LINE

    out = []
    rows = (s.query(Clip, Project).join(Project, Project.id == Clip.project_id)
            .filter(Clip.destination_id == dest_id, Clip.status.in_(["queued", "rendered", "uploaded"]),
                    Project.mode.in_(["cc", "permission"])).order_by(Clip.id.desc()).limit(200).all())
    rows.sort(key=lambda cp: 0 if dish and dish in (cp[1].title or "").lower() else 1)
    prof = _blocked_prof(dest_id)
    for c, p in rows:
        if len(out) >= 4:
            break
        if not _licensed(p) or problem(c, p) or blocked_word(dest_id, p.title or "", p.tags or [], prof):
            continue  # (problem: the creator on the never-use list after a strike, removed / rejected on YouTube, ...)
        src = next((x for x in (Path(DATA_DIR) / "clips" / str(c.id) / "body.mp4", Path(c.output_path or "")) if str(x) and x.exists()), None)
        if src is None:
            continue
        link = f"https://youtu.be/{p.video_id}" if p.video_id else (p.url or "")
        out.append({"clip": c.id, "t": round(max(1.0, ((c.end or 0) - (c.start or 0)) / 2), 2), "what": (p.title or "")[:80],
                    "credit": f"{p.channel or 'the creator'} ({link})", "license": LICENSE_LINE.get(p.mode, "")[:160],
                    "source": link})
    return out


def _footage_for(s, dest_id: int, dish: str, limit: int = 6) -> list[dict]:
    """Sections of the channel's own licensed source videos (CC BY, or the creator's permission note): the real food
    footage under a film. The helper downloads each section itself (the same download as a clip's) and credits it like
    the clip. The dish's own videos first."""
    from .longvideo import _licensed, problem
    from .metadata import LICENSE_LINE

    out, seen = [], set()
    rows = (s.query(Clip, Project).join(Project, Project.id == Clip.project_id)
            .filter(Clip.destination_id == dest_id, Clip.status.in_(["queued", "rendered", "uploaded"]),
                    Project.mode.in_(["cc", "permission"]), Project.video_id.isnot(None)).order_by(Clip.id.desc()).limit(300).all())
    words = [w for w in (dish or "").split() if len(w) >= 3]

    def match(p):
        text = f"{p.title or ''} {' '.join(p.tags or [])}".lower()
        return bool(words) and all(w in text for w in words)

    rows.sort(key=lambda cp: 0 if match(cp[1]) else 1)
    prof = _blocked_prof(dest_id)
    rows = [cp for cp in rows if not blocked_word(dest_id, cp[1].title or "", cp[1].tags or [], prof)]  # a blocked word
    # the same checks as a clip in a long video (longvideo.problem): a creator on the never-use list after a strike, a clip
    # removed / rejected / blocked on YouTube, kept private, its licence, the quality check — never under a film
    bad_vid = {cp[1].video_id for cp in rows if problem(*cp) in ("creator on the never-use list", "licence does not allow reuse",
                                                                 "removed / rejected / blocked on YouTube")}
    rows = [cp for cp in rows if cp[1].video_id not in bad_vid and not problem(*cp)]
    per_video: dict = {}  # in a source video's title or tags keeps it out of the films too (niche_guard.blocked_hit)
    matched = sum(1 for _c, p in rows if match(p))
    scans: dict = {}  # the whole of each licensed video about the dish (CC BY / permission cover all of it): the helper
    for c, p in rows:  # looks through it for the stretches that show the finished dish (worker/dish_look.py)
        if match(p) and p.video_id not in scans and len(scans) < 3 and _licensed(p) and 0 < int(p.duration or 0) <= 3600:
            link = f"https://youtu.be/{p.video_id}"
            scans[p.video_id] = {"clip": c.id, "video_id": p.video_id, "scan": True, "duration": int(p.duration),
                                 "start": 0.0, "end": float(p.duration), "what": (p.title or "")[:80],
                                 "credit": f"{p.channel or 'the creator'} ({link})", "license": LICENSE_LINE.get(p.mode, "")[:160],
                                 "source": link, "dish_match": True}
    for c, p in rows:
        if len(out) >= limit:
            break
        if not match(p) and matched >= 2:
            break  # enough of the dish itself: never footage of another dish under this story
        if (p.video_id, int(c.start or 0)) in seen or per_video.get(p.video_id, 0) >= 3 or not _licensed(p)                 or c.start is None or c.end is None:
            continue
        seen.add((p.video_id, int(c.start)))
        per_video[p.video_id] = per_video.get(p.video_id, 0) + 1
        link = f"https://youtu.be/{p.video_id}"
        out.append({"clip": c.id, "video_id": p.video_id, "start": round(float(c.start), 2),
                    "end": round(min(float(c.end), float(c.start) + 30), 2), "what": (p.title or "")[:80],
                    "credit": f"{p.channel or 'the creator'} ({link})", "license": LICENSE_LINE.get(p.mode, "")[:160],
                    "source": link, "dish_match": match(p)})
    return list(scans.values()) + out


def plan(fmt: str, target: datetime | None, by: str = "timed", cfg: dict | None = None, topic_text: str = "",
         lang: str = "", ask: bool | None = None) -> dict:
    """Create a film. topic_text = the owner's own topic (else one is picked). ask = show the story and the finished
    video first (default from the setting: ask_typed for typed topics, ask_auto for automatic ones). A typed topic that
    asks first gets its day only when the owner presses Upload (target None)."""
    cfg = cfg or settings()
    now = utcnow()
    typed = bool((topic_text or "").strip())
    ask = (cfg["ask_typed"] if typed else cfg["ask_auto"]) if ask is None else bool(ask)
    with SessionLocal() as s:
        did = dest_for(s, cfg)
        if did is None:
            return {"skipped": "connect a YouTube channel first"}
        if typed:
            tt = re.sub(r"\s+", " ", topic_text).strip()[:120]
            topic = {"topic": tt[:1].upper() + tt[1:], "dish": fp.dish_of(tt), "why": "typed by you"}
            hit = blocked_word(did, topic["topic"], [topic["dish"]] if topic["dish"] else [])
            if hit:
                return {"skipped": f"This channel never posts about “{hit}” (its blocked words): no film about it."}
        else:
            topic = pick_topic(now, dest_id=did)
        if topic is None:
            return {"skipped": f"every topic was used in the last {REPEAT_DAYS} days"}
        placed = {"slot": None, "moved": None}
        if target is not None:
            placed = place(s, did, target, fmt, max(1, per_day_now(cfg)[0]))
            if placed.get("skipped"):
                s.rollback()
                _note(skipped=f"Film for {_iso(target)[:10]} skipped: {placed['skipped']}", tried=_iso(now))
                return {"skipped": placed["skipped"]}
        lang = lang if lang in fp.LANGS else lang_for(s, did, cfg)
        voice = pick_voice(cfg, lang)
        seed = fp.SEED_BY_KEY.get(topic["dish"]) or {}
        last = _state().get("last_structure")
        structure = fp.next_structure(last, seed.get("structure"), len(used_topics(now)))
        d = s.get(Destination, did)
        p = Project(url="", video_id=None, title=topic["topic"], channel=d.name or "", channel_url=None,
                    license="Own cinematic film (photos: free licences, each credited in the description)", mode=MODE,
                    permission_note=None, description="", tags=[], duration=0)
        s.add(p)
        s.flush()
        est = fp.FORMATS[fmt]["est"]
        c = Clip(project_id=p.id, start=0.0, end=est, aspect=fp.FORMATS[fmt]["aspect"], title=topic["topic"], description="",
                 tags=[], destination_id=did, autoqueue=not ask, meta_edited=True, short_cover=False, reframe=False,
                 frame_title=False, cta_on=False, credit_on=False, status="draft", error=None, publish_at=placed["slot"],
                 thumb_text=(topic["dish"] or topic["topic"]).upper()[:60],
                 kw={"basis": "film", "film": {"v": 1, "format": fmt, "topic": topic["topic"], "dish": topic["dish"],
                                              "why": topic["why"], "lang": lang, "voice": voice, "structure": structure,
                                              "last_structure": last, "target": _iso(target), "by": by, "at": _iso(now),
                                              "state": "story_wanted" if ask else "wanted", "ask": ask, "typed": typed,
                                              "tries": 0, "moved": placed.get("moved"),
                                              "frames": _frames_for(s, did, topic["dish"]), "style": "footage",
                                              "footage": _footage_for(s, did, topic["dish"])}})
        s.add(c)
        s.commit()
        cid = c.id
        _remember_topic(topic["topic"], topic["dish"], cid, now)
        if topic.get("why") == "your queue":
            _take_from_queue(topic["topic"])
        _note(last_structure=structure, skipped=None, planned={"cid": cid, "topic": topic["topic"], "format": fmt,
                                                               "publish": _iso(placed["slot"])})
    try:
        from . import acl

        acl.record_here(PERM, f"Film planned: {topic['topic'][:100]} (#{cid}, {fmt})")
    except Exception:  # noqa: BLE001
        pass
    return {"cid": cid, "topic": topic["topic"], "format": fmt, "publish_at": _iso(placed["slot"]), "moved": placed.get("moved"),
            "structure": structure, "ask": ask}


def give_back(s, c) -> None:
    """A film lost its day (not made in time, failed, cancelled, discarded): its day goes back to the Shorts. The film
    had moved one Short from that day (`from`) to the end of its line (`to`). Normally that Short is still at `to` and
    goes back. The same-video spreading (tuneups.spread_sources / respace_waiting) may have exchanged its time with
    another waiting clip meanwhile: then the clip that holds the end-of-line slot `to` now takes the day back (the line
    loses its extra end slot, no gap appears anywhere). Never a clip on YouTube, a film / long video / PC-folder clip;
    that other clip never into a clash: not when another clip of its source video has that local day (then nothing
    moves). The Short itself always goes back to its own time (it was there before the film came)."""
    mv = (c.kw.get("film") or {}).get("moved") if isinstance(c.kw, dict) else None
    if not mv or not mv.get("cid"):
        return
    m = s.get(Clip, int(mv["cid"]))
    was, now_at = _dt(mv.get("from")), _dt(mv.get("to"))
    if was is None or now_at is None or was < utcnow() + timedelta(minutes=30):
        return
    from .longvideo import MOVABLE

    def movable(x) -> bool:
        return (x is not None and x.youtube_id is None and x.status in MOVABLE and x.publish_at is not None
                and x.pc_item_id is None and not (x.kw or {}).get("basis"))

    def at_to(x) -> bool:
        return abs((x.publish_at - now_at).total_seconds()) <= 60

    pick = m if movable(m) and at_to(m) else None
    if pick is None and m is not None:  # spreading moved the Short: whoever holds the end slot now
        pick = next((x for x in s.query(Clip).filter(Clip.destination_id == m.destination_id, Clip.publish_at.isnot(None),
                                                    Clip.publish_at.between(now_at - timedelta(seconds=60),
                                                                            now_at + timedelta(seconds=60)))
                     if movable(x) and at_to(x)), None)
    if pick is None or (pick is not m and _same_source_day(s, pick, was)):
        return  # (the Short itself goes back to where it was before the film came; another clip never into a clash)
    pick.publish_at = was
    c.kw = {**c.kw, "film": {**c.kw["film"], "moved": {**mv, "given_back": _iso(utcnow()), "given_to": pick.id}}}


def _same_source_day(s, x, when) -> bool:
    """Would clip x at `when` share a local day with another clip of its source video (tuneups.spread_order's rule)?"""
    from .autopilot import HOLDS_SLOT
    from .tuneups import IST, _posts, source_key

    try:
        tz = int(_posts().get("tz_offset") if _posts().get("tz_offset") is not None else IST)
    except Exception:  # noqa: BLE001
        tz = IST
    day = (when - timedelta(minutes=tz)).date()
    key = source_key(s.get(Project, x.project_id), x.project_id)
    for o in s.query(Clip).filter(Clip.destination_id == x.destination_id, Clip.id != x.id, Clip.publish_at.isnot(None),
                                  Clip.publish_at.between(when - timedelta(days=2), when + timedelta(days=2))):
        if (o.status in HOLDS_SLOT or o.youtube_id) and (o.publish_at - timedelta(minutes=tz)).date() == day \
                and source_key(s.get(Project, o.project_id), o.project_id) == key:
            return True
    return False


def lose_day(s, c, error: str, state: str = "failed") -> None:
    """The film leaves the line: failed / cancelled / discarded, its day (and the moved Short) given back."""
    give_back(s, c)
    c.status, c.autoqueue, c.publish_at, c.error = "failed", False, None, error
    c.kw = {**c.kw, "film": {**c.kw["film"], "state": state}}


def films_due(now: datetime | None = None) -> dict:
    """Timed job (every 30 min): plan the films of the next days, give up on films not made in time."""
    now = now or utcnow()
    out = {"planned": [], "gave_up": 0}
    if not allowed():
        return out
    cfg = settings()
    with SessionLocal() as s:
        for c in films(s):
            f = c.kw["film"]
            if f.get("state") in OPEN and c.status == "draft" and c.publish_at and c.publish_at - now < GIVE_UP:
                from . import botpause

                why = ("downloads were paused: YouTube's bot check on the helper PC" if botpause.waits(now) and needs_youtube(f)
                       else "is the helper PC on and ready for films?")
                lose_day(s, c, f"Film not made in time ({why}). Its day went back to the Shorts.")
                out["gave_up"] += 1
        s.commit()
    if not cfg["on"]:
        return out
    ok, why = helper_ready()
    if not ok:  # nobody can make it: plan nothing (a planned film would push a Short away and then give up)
        _note(skipped=f"No film planned: the helper PC is not ready for films ({why}).", tried=_iso(now))
        out["waiting"] = why
        return out
    for fmt in ("short", "long"):
        with SessionLocal() as s:
            taken = {(c.kw["film"].get("target"), c.kw["film"].get("format")) for c in films(s)}
        for t in targets(cfg, fmt, now, BUILD_AHEAD):
            if (_iso(t), fmt) in taken:
                continue
            res = plan(fmt, t, "timed", cfg)
            out["planned"].append(res)
            break  # one at a time (the helper makes them one after another)
    return out


def make_now(fmt: str = "short") -> dict:
    cfg = settings()
    now = utcnow()
    with SessionLocal() as s:
        if dest_for(s, cfg) is None:
            return {"skipped": "connect a YouTube channel first"}
    ok, why = helper_ready()
    if not ok:
        return {"skipped": f"The helper PC is not ready for films ({why}). Start it (it installs what it needs by itself)."}
    with SessionLocal() as s:
        taken = {c.kw["film"].get("target") for c in films(s)}
    for t in targets(cfg, fmt, now, NOW_AHEAD, ahead=timedelta(hours=6)) or []:
        if _iso(t) not in taken:
            return plan(fmt, t, "now", cfg)
    t = (now + timedelta(days=1)).replace(minute=0, second=0, microsecond=0)
    return plan(fmt, t, "now", cfg)


def cancel_waiting(why: str) -> int:
    n = 0
    with SessionLocal() as s:
        for c in films(s):
            if c.kw["film"].get("state") in OPEN and c.status == "draft" and c.youtube_id is None:
                lose_day(s, c, why, "cancelled")
                n += 1
        s.commit()
    return n


# ---------------------------------------------------------------- the helper PC
def _is_owner() -> bool:
    try:
        from . import tenant

        return tenant.current() == tenant.OWNER
    except Exception:  # noqa: BLE001
        return False


def omni_allowed() -> bool:
    """The owner's OmniVoice voices may be used: ONLY in the owner's own copy (CC-BY-NC weights, a non-monetised channel),
    and only when the owner's helper PC said it has them (D:\voicestudio)."""
    return _is_owner() and bool((_state().get("helper") or {}).get("omni"))


def omni_voices() -> list[str]:
    return [v for v in ((_state().get("helper") or {}).get("omni") or []) if v in OMNI_VOICES] if omni_allowed() else []


def pick_voice(cfg: dict, lang: str) -> str:
    """omni:<voice> (the owner's saved voices, alternating by default) for Hindi films where allowed, else edge-tts."""
    have = omni_voices()
    if have and lang == "hi" and cfg.get("voice_mode") != "edge":
        mode = cfg.get("voice_mode") or "alternate"
        if mode in have:
            return "omni:" + mode
        last = _state().get("last_omni")
        nxt = next((v for v in have if v != last), have[0])
        _note(last_omni=nxt)
        return "omni:" + nxt
    return cfg["voice"] or fp.VOICES.get(lang, fp.VOICES["en"])


def note_helper(v: str | None):
    """What the helper said about films on its poll ("1[;omni=a,b]", "busy:<clip>" or "0:<why>"); written at most every
    10 minutes. The voices it has are kept while it is busy."""
    if v is None:
        return
    v = v[:200]
    st = _state().get("helper") or {}
    base, _, extra = v.partition(";")
    omni = st.get("omni") or []
    if not base.startswith("busy:"):
        omni = [x for x in (extra[5:].split(",") if extra.startswith("omni=") else []) if x in OMNI_VOICES]
    at = _dt(st.get("at"))
    if st.get("v") == base and st.get("omni", []) == omni and at and utcnow() - at < timedelta(minutes=10):
        return
    _note(helper={"v": base, "omni": omni, "at": _iso(utcnow())})


def helper_ready() -> tuple[bool, str]:
    st = _state().get("helper") or {}
    at = _dt(st.get("at"))
    if not at or utcnow() - at > HELPER_FRESH:
        return False, "no helper PC has called in lately"
    v = st.get("v") or ""
    if v.startswith("busy:"):
        return True, f"making film #{v[5:]}"
    return (True, "ready") if v == "1" else (False, v[2:] if v.startswith("0:") else v or "not ready")


def helper_jobs(now: datetime, wid: int, film_header: str | None) -> list[dict]:
    """At most one film job, to a helper that says it can make films; never while another film is being made.
    Two stages: "story" (write the story, find photo choices, a voice sample: shown to the owner first when the film
    asks) and "make" (the video; with the owner's edited story and photo picks when there are some)."""
    note_helper(film_header)
    film_header = (film_header or "").partition(";")[0] or None
    if film_header and film_header.startswith("busy:"):  # still making one: keep its lease, offer nothing else
        try:
            busy = int(film_header[5:])
        except ValueError:
            return []
        with SessionLocal() as s:
            c = s.get(Clip, busy)
            if c is not None and is_film(c) and c.kw["film"].get("state") in ("making", "story_making") \
                    and c.kw["film"].get("worker") == wid:
                # only the lease column: a delivery of this very film may be writing kw right now (never overwritten)
                s.execute(update(Clip).where(Clip.id == busy, Clip.status == "draft").values(job_lease=now))
                s.commit()
        return []
    if film_header != "1" or not allowed():
        return []
    with SessionLocal() as s:
        rows = [c for c in films(s) if c.status == "draft" and c.kw["film"].get("state") in STORY + WAITING]
        for c in rows:
            f = c.kw["film"]
            lease = max([x for x in (_dt(f.get("lease")), c.job_lease) if x is not None], default=None)
            if f.get("state") in ("making", "story_making") and lease and now - lease < LEASE:
                return []  # one film at a time
        # a story the owner is waiting for first (it takes minutes), then by publish time
        rows.sort(key=lambda c: (0 if c.kw["film"].get("state") in STORY else 1, c.publish_at or now, c.id))
        from . import botpause

        yt = botpause.allowed(now)  # YouTube's bot check: None = as usual, 0 = paused (or the careful probe is out), 1 = one
        for c in rows:
            f = dict(c.kw["film"])
            story = f.get("state") in STORY
            if yt == 0 and needs_youtube(f):  # the film maker downloads the channel's own videos from YouTube (the whole
                continue  # video at 144p + the dish stretches): held like every clip download while the pause runs
            if int(f.get("tries") or 0) >= MAX_TRIES:
                lose_day(s, c, f"The helper PC could not make this film ({MAX_TRIES} tries): " + (f.get("error") or "unknown error"))
                continue
            f.update(state="story_making" if story else "making", lease=_iso(now), tries=int(f.get("tries") or 0) + 1,
                     worker=wid, progress={"stage": "starting on the helper PC", "pct": None, "at": _iso(now)})
            c.kw = {**c.kw, "film": f}
            c.job_lease = now
            s.commit()
            if yt == 1 and needs_youtube(f):  # after the pause ended by its own time: this film is the one careful download
                botpause.sent(now)  # (the next waits for its answer; a delivered film ends the series: deliver -> success)
            frames = [{"url": f"/api/worker/film-frame/{c.id}/{i}", **{k: x[k] for k in ("what", "credit", "license", "source")}}
                      for i, x in enumerate(f.get("frames") or []) if not source_blocked(s, x)]
            voice = f["voice"]
            if str(voice).startswith("omni:") and not omni_allowed():  # the CC-BY-NC voices: the owner's copy only
                voice = fp.VOICES.get(f["lang"], fp.VOICES["en"])
            job = {"type": "film", "stage": "story" if story else "make", "clip_id": c.id, "topic": f["topic"],
                   "dish": f.get("dish"), "format": f["format"], "lang": f["lang"], "voice": voice,
                   "style": f.get("style", "footage"),
                   "footage": [x for x in f.get("footage") or [] if not source_blocked(s, x)],  # struck since the plan: out
                   "structure": f.get("structure"), "last_structure": f.get("last_structure"), "frames": frames,
                   "prefer_seed": not f.get("ask"),  # unchecked films use the hand-checked story of a seeded topic
                   "dish_ok": bool(f.get("dish_ok")),  # the owner saw "not enough footage" in the review and made it anyway
                   "blocked": blocked_words_text(c.destination_id)}  # Commons photos / videos named with one are never used
            d = f.get("draft") or {}
            if not story and d.get("script"):  # the owner's checked story and photo picks
                cands = d.get("candidates") or []
                job["script"] = d["script"]
                job["photos"] = [(cands[i][k] if (k is not None and i < len(cands) and 0 <= k < len(cands[i])) else None)
                                 for i, k in enumerate(d.get("choice") or [])]
            return [job]
        s.commit()
    return []


def source_blocked(s, ref: dict) -> str:
    """Why an offered footage window / clip frame (from the channel's own clips) may no longer be used: its creator is on
    the never-use list after a strike, or its licence no longer allows reuse. '' = fine."""
    from . import strikes
    from .longvideo import _licensed

    c = s.get(Clip, int(ref.get("clip") or 0)) if ref.get("clip") else None
    p = s.get(Project, c.project_id) if c is not None and c.project_id else None
    if p is None and ref.get("video_id"):
        p = s.query(Project).filter(Project.video_id == ref["video_id"]).first()
    if p is None:
        return ""
    if strikes.is_blocked(p.channel_url):
        return f"creator on the never-use list ({p.channel or p.channel_url or 'a creator'})"
    if not _licensed(p):
        return "licence does not allow reuse"
    return ""


def film_sources_blocked(s, c) -> str:
    """A made film: does it use footage / a frame of a creator now on the never-use list (or whose licence changed)?"""
    f = c.kw.get("film") or {}
    used = {str(x.get("source") or "") for x in f.get("photos") or [] if x.get("own_clip")}
    for ref in list(f.get("footage") or []) + list(f.get("frames") or []):
        if str(ref.get("source") or "") in used:
            why = source_blocked(s, ref)
            if why:
                return why
    return ""


FILM_HELD = "Held: this film uses footage of a creator on the never-use list after a strike ({why}), so it is not uploaded. Discard it, or make the film again."


FILM_MAX = 900 * 1024 * 1024  # a film upload (the mp4 + 3 thumbnails + meta)
STORY_MAX = 80 * 1024 * 1024  # a story upload (photo previews + a voice sample)
PIC_MAX = 6 * 1024 * 1024  # one thumbnail / preview
DISK_SPARE = 200 * 1024 * 1024  # left free on the server's disk after a film upload (it had 0.7 GB free on 30 Nov)


def upload_gate(request, cid: int, limit: int):
    """A helper's film / story upload: refused BEFORE its body is read when it is too large or the server's disk cannot
    take it (the form parser spools every part to a temporary file first, then the film is written: twice the size). A
    short disk is not the film's fault: its try is given back and it waits."""
    import shutil

    from fastapi import HTTPException

    try:
        n = int(request.headers.get("content-length") or "")
    except ValueError:
        raise HTTPException(411, "the upload must say its size (Content-Length)")
    if n > limit:
        raise HTTPException(413, f"the upload is too large ({n // 2**20} MB, at most {limit // 2**20} MB)")
    try:
        free = shutil.disk_usage(DATA_DIR).free
    except OSError:
        free = None
    if free is not None and free < 2 * n + DISK_SPARE:
        with SessionLocal() as s:
            c = s.get(Clip, cid)
            if c is not None and is_film(c) and c.kw["film"].get("state") in ("making", "story_making"):
                f = dict(c.kw["film"])
                f.update(state="story_wanted" if f["state"] == "story_making" else "wanted", lease=None,
                         tries=max(0, int(f.get("tries") or 0) - 1),
                         progress={"stage": f"waiting: the server's disk is short ({free // 2**20} MB free)", "pct": None,
                                   "at": _iso(utcnow())})
                c.kw, c.job_lease = {**c.kw, "film": f}, None
                s.commit()
        raise HTTPException(507, f"the server's disk is short ({free // 2**20} MB free, {(2 * n + DISK_SPARE) // 2**20} MB needed)")


def needs_youtube(f: dict) -> bool:
    """Does making this film ask YouTube for anything? A footage film with the channel's own licensed videos does (the
    helper downloads them: the whole video at 144p to look through, then the dish stretches and the clip windows);
    Commons photos and videos do not."""
    return (f.get("style") or "footage") == "footage" and any(x.get("video_id") for x in f.get("footage") or [])


def failed(cid: int, error: str) -> dict:
    from . import botpause

    if botpause.is_bot(error):  # YouTube's bot check on the helper's address: not this film's fault
        with SessionLocal() as s:
            c = s.get(Clip, cid)
            if c is None or not is_film(c):
                return {"ok": False}
            f = dict(c.kw["film"])
            if f.get("state") not in ("making", "story_making"):
                return {"ok": True, "ignored": True}
            f.update(state="story_wanted" if f["state"] == "story_making" else "wanted", lease=None,
                     tries=max(0, int(f.get("tries") or 0) - 1),  # the try is given back
                     progress={"stage": "waiting: YouTube is asking the helper PC to prove it is not a robot", "pct": None,
                               "at": _iso(utcnow())})
            c.kw = {**c.kw, "film": f}
            c.job_lease = None
            s.commit()
        botpause.hit(what=f"film {cid}")  # one flagged address holds every download: clips and films alike
        return {"ok": True, "paused": True}
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            return {"ok": False}
        f = dict(c.kw["film"])
        if f.get("state") not in ("making", "story_making"):
            return {"ok": True, "ignored": True}
        if (error or "").startswith(fp.NO_FOOTAGE):  # the sources do not show the dish: never a film of something else
            nt = pick_topic(utcnow(), avoid={f.get("topic") or ""})
            note = (error or "")[:300].rstrip(".") + "." + (f" Next topic: {nt['topic']} (Make one now, or add it to the queue)." if nt else "")
            f.update(lease=None, error=note, next_topic=nt["topic"] if nt else None,
                     progress={"stage": "not made: not enough footage", "pct": None, "at": _iso(utcnow())})
            c.kw = {**c.kw, "film": f}
            lose_day(s, c, note, "no_footage")
            s.commit()
            return {"ok": True, "no_footage": True}
        f.update(state="story_wanted" if f["state"] == "story_making" else "wanted", lease=None, error=(error or "")[:300],
                 progress={"stage": "failed, trying again: " + (error or "")[:120], "pct": None, "at": _iso(utcnow())})
        c.kw = {**c.kw, "film": f}
        if int(f.get("tries") or 0) >= MAX_TRIES:
            lose_day(s, c, f"The helper PC could not make this film ({MAX_TRIES} tries): {(error or '')[:300]}")
        s.commit()
    return {"ok": True}


def progress(cid: int, stage: str, pct) -> dict:
    """What the helper is doing right now (shown on the card): writing the story, finding photos, voice, rendering n%."""
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c) or c.kw["film"].get("state") not in ("making", "story_making"):
            return {"ok": False}
        try:
            pct = None if pct is None else max(0, min(100, int(pct)))
        except (TypeError, ValueError):
            pct = None
        c.kw = {**c.kw, "film": {**c.kw["film"], "lease": _iso(utcnow()),
                                 "progress": {"stage": str(stage or "")[:120], "pct": pct, "at": _iso(utcnow())}}}
        s.commit()
    return {"ok": True}


# ---------------------------------------------------------------- the story first (the owner checks it before making)
FREE_RE = re.compile(r"public domain|^pd\b|^pd-|cc0|cc[- ]by(?!.*\bnc\b)(?!.*\bnd\b)", re.I)


def story_dir(cid: int) -> Path:
    return Path(DATA_DIR) / "clips" / str(cid) / "story"


def _normal_line(x: dict, old: dict | None, lang: str) -> dict:
    """An edited line, checked like the AI's (3-34 words, no link, no Devanagari in Hinglish)."""
    text = fp._clean_text(x.get("text"))
    nw = len(text.split())
    if nw < 3 or nw > 34 or re.search(r"https?://|www\.", text) or (lang == "hinglish" and fp.DEVANAGARI.search(text)):
        raise ValueError(f"Line “{text[:40]}”: 3-34 words, no links" + (", Roman letters only" if lang == "hinglish" else "") + ".")
    base = dict(old or {})
    typed = fp._typed(x.get("typed") if x.get("typed") is not None else base.get("typed"), text)
    same = text == (old or {}).get("text")
    base.update(text=text, typed=typed, key=fp._key_word(text, typed), year=fp._year(text),
                place=base.get("place", "") if same else fp.find_place(text))
    if not same:
        base.pop("camera", None)
        base.pop("sound", None)
    return base


def deliver_story(cid: int, meta_raw: str, files: dict) -> dict:
    """The helper wrote the story and found photo choices: kept for the owner to check (state "review"), or made at
    once when this film does not ask first."""
    try:
        meta = json.loads(meta_raw or "{}")
    except ValueError:
        raise Refused("the story is not readable")
    script = meta.get("script") if isinstance(meta.get("script"), dict) else None
    if not script or not isinstance(script.get("lines"), list) or not script["lines"]:
        raise Refused("no story was sent")
    cands = meta.get("candidates") if isinstance(meta.get("candidates"), list) else []
    clean_c = []
    for row in cands[:30]:
        good = []
        for d in (row or [])[:4]:
            if not isinstance(d, dict):
                continue
            if not d.get("own_clip") and not FREE_RE.search(str(d.get("license") or "")):
                continue  # a non-free picture is never offered
            if d.get("own_clip") and not str(d.get("url") or "").startswith(f"/api/worker/film-frame/{cid}/"):
                continue  # a clip frame only from this film's own offered frames
            good.append({k: str(d.get(k) or "")[:400] for k in ("title", "url", "thumb", "credit", "license", "license_url", "source", "what")}
                        | {"w": int(d.get("w") or 0), "h": int(d.get("h") or 0), "own_clip": bool(d.get("own_clip")),
                           "pic": str(d.get("pic") or "")[:20]})
        clean_c.append(good)
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            raise LookupError("not a film")
        f = dict(c.kw["film"])
        if f.get("state") not in STORY:
            raise LookupError(f"no story was asked for ({f.get('state')})")
        sd = story_dir(cid)
        sd.mkdir(parents=True, exist_ok=True)
        for name, data in (files or {}).items():
            if re.fullmatch(r"(p\d{1,2}_\d|voice)\.(jpg|mp3)", name) and len(data) < 3 * 1024 * 1024:
                (sd / name).write_bytes(data)
        lines = script["lines"][:30]
        clean_c = (clean_c + [[]] * len(lines))[:len(lines)]
        choice = [0 if clean_c[i] else None for i in range(len(lines))]
        if isinstance(meta.get("choice"), list):
            for i, k in enumerate(meta["choice"][:len(lines)]):
                if isinstance(k, int) and 0 <= k < len(clean_c[i]):
                    choice[i] = k
        words = sum(len(str(x.get("text", "")).split()) for x in lines)
        draft = {"script": {**script, "lines": lines}, "candidates": clean_c, "choice": choice,
                 "est": round(words / 2.5 + 0.32 * len(lines) + 2.7, 1), "voice_ok": (sd / "voice.mp3").exists(),
                 "at": _iso(utcnow()), "watch": fp.watch_check({**script, "lines": lines}),
                 "dish": _dish_view(meta.get("dish_look"))}
        f.update(draft=draft, lease=None, state="review" if f.get("ask") else "wanted", tries=0,
                 progress={"stage": "story ready" if f.get("ask") else "story ready, making the video", "pct": None,
                           "at": _iso(utcnow())})
        c.kw = {**c.kw, "film": f}
        s.commit()
    if needs_youtube(f) and (meta.get("dish_look") or {}).get("have") is not None:
        from . import botpause  # the story stage looked through the channel's videos on YouTube: downloads work again

        botpause.success()
    return {"ok": True, "state": f["state"]}


def _dish_view(v) -> dict | None:
    """What the helper found of the finished dish (story stage) or showed of it (made film), cleaned for the card."""
    if not isinstance(v, dict):
        return None
    num = lambda k: round(float(v.get(k) or 0), 3) if isinstance(v.get(k), (int, float)) else None  # noqa: E731
    return {"ok": bool(v.get("ok")), "have": num("have"), "need": num("need"), "share": num("share"),
            "first": str(v.get("first") or "")[:10] or None, "note": str(v.get("note") or "")[:300]}


def save_draft(cid: int, lines: list | None, choice: list | None, action: str, voice: str | None = None) -> dict:
    """The owner's edits of a story in review: line texts, photo picks (-1 = no photo); then make / rewrite / save."""
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            raise LookupError("not a film")
        f = dict(c.kw["film"])
        if f.get("state") != "review":
            raise ValueError("This story is not waiting for you any more.")
        d = dict(f.get("draft") or {})
        old = list((d.get("script") or {}).get("lines") or [])
        if lines is not None:
            if not 2 <= len(lines) <= 30:
                raise ValueError("A story needs 2 to 30 lines.")
            new = [_normal_line(x if isinstance(x, dict) else {"text": x}, old[i] if i < len(old) else None, f.get("lang") or "en")
                   for i, x in enumerate(lines)]
            d["script"] = fp.annotate({**(d.get("script") or {}), "lines": new})
            d["candidates"] = (list(d.get("candidates") or []) + [[]] * len(new))[:len(new)]
            d["choice"] = (list(d.get("choice") or []) + [None] * len(new))[:len(new)]
            words = sum(len(x["text"].split()) for x in new)
            d["est"] = round(words / 2.5 + 0.32 * len(new) + 2.7, 1)
            d["watch"] = fp.watch_check(d["script"])  # the "interesting to watch" check again, on the edited story
        if choice is not None:
            ch = list(d.get("choice") or [])
            cands = d.get("candidates") or []
            for i, k in enumerate(choice[:len(ch)]):
                n = len(cands[i]) if i < len(cands) else 0
                try:
                    k = None if k is None else int(k)
                except (TypeError, ValueError):
                    continue
                ch[i] = None if (k is None or k < 0) else (k if k < n else ch[i])
            d["choice"] = ch
        f["draft"] = d
        if voice:  # the owner picks the voice for this film (the saved voices only where allowed)
            from .tts import VOICES

            if voice.startswith("omni:") and voice[5:] in omni_voices():
                f["voice"] = voice
            elif voice in VOICES:
                f["voice"] = voice
            else:
                raise ValueError("That voice is not available here.")
        if action == "make":
            f["dish_ok"] = True  # the owner saw what the footage shows (and any "not enough footage") and chose to make it
            f.update(state="wanted", tries=0, lease=None, progress={"stage": "waiting for the helper PC", "pct": None, "at": _iso(utcnow())})
        elif action == "rewrite":
            f.update(state="story_wanted", tries=0, lease=None, draft=None,
                     progress={"stage": "writing a new story", "pct": None, "at": _iso(utcnow())})
        c.kw = {**c.kw, "film": f}
        s.commit()
        return {"ok": True, "state": f["state"]}


def first_slot(s, c, cfg: dict, now: datetime) -> dict:
    """The day an approved film goes up: the next film day of its format still free (at least an hour away)."""
    f = c.kw["film"]
    taken = {x.kw["film"].get("target") for x in films(s) if x.id != c.id and x.publish_at}
    n = max(1, per_day_now(cfg)[0])
    for t in targets(cfg, f["format"], now, NOW_AHEAD, ahead=timedelta(hours=1)):
        if _iso(t) not in taken:
            return place(s, c.destination_id, t, f["format"], n)
    return place(s, c.destination_id, (now + timedelta(hours=3)).replace(minute=0, second=0, microsecond=0), f["format"], n)


def approve(cid: int) -> dict:
    """The owner watched the finished film and pressed Upload: it gets its day (if it has none) and joins the line."""
    now = utcnow()
    cfg = settings()
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            raise LookupError("not a film")
        f = dict(c.kw["film"])
        if f.get("state") != "approve" or c.status not in ("rendered", "queued"):
            raise ValueError("This film is not waiting for your OK.")
        if not c.publish_at or c.publish_at < now + timedelta(minutes=30):
            c.publish_at = None
            s.flush()
            placed = first_slot(s, c, cfg, now)
            if placed.get("skipped"):
                s.rollback()
                raise ValueError("No day for it: " + placed["skipped"])
            c = s.get(Clip, cid)
            c.publish_at = placed["slot"]
            f["target"] = _iso(placed["slot"])
        f.update(state="made", approved_at=_iso(now))
        c.kw = {**c.kw, "film": f}
        c.autoqueue, c.status, c.error = True, "queued", None
        s.commit()
        return {"ok": True, "publish_at": _iso(c.publish_at)}


def discard(cid: int) -> dict:
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            raise LookupError("not a film")
        if c.youtube_id or c.status in ("uploading", "uploaded"):
            raise ValueError("This film is already on YouTube.")
        lose_day(s, c, "Discarded by you.", "discarded")
        s.commit()
    return {"ok": True}


def frame_file(cid: int, n: int) -> Path | None:
    """The fallback picture n of a film: one frame of the channel's own licensed clip (made once, kept)."""
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            return None
        fr = (c.kw["film"].get("frames") or [])
        if not 0 <= n < len(fr):
            return None
        x = fr[n]
        src_c = s.get(Clip, int(x["clip"]))
        if src_c is None:
            return None
        src = next((p for p in (Path(DATA_DIR) / "clips" / str(src_c.id) / "body.mp4", Path(src_c.output_path or ""))
                    if str(p) and p.exists()), None)
    if src is None:
        return None
    out = Path(DATA_DIR) / "clips" / str(cid) / "frames" / f"f{n}.jpg"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([ffmpeg_bin(), "-y", "-v", "error", "-ss", f"{float(x.get('t') or 1):.2f}", "-i", str(src),
                        "-frames:v", "1", "-q:v", "3", str(out)], capture_output=True, timeout=120)
    return out if out.exists() else None


# ---------------------------------------------------------------- delivery
TITLE_TAILS = {"en": [" 🤯", " 🍛", " 😱", " 👀", " 🔥"], "hinglish": [" 🤯", " 😋", " 😱", " 👀", " 🔥"],
               "hi": [" 🤯", " 😋", " 😱", " 👀", " 🔥"]}


def film_title(script: dict, topic: str, lang: str, cid: int) -> str:
    """A hook title in app/hooks.py's style: short (about 60 characters), a curiosity question / statement, one emoji."""
    from .hooks import AIM

    t = (script.get("title") or "").strip()
    if not t or len(t) > AIM - 3 or t.lower() == topic.lower():
        first = (script.get("lines") or [{}])[0].get("text", "")
        t = first if first.endswith("?") and len(first) <= AIM - 3 else topic
    t = re.sub(r"\s+", " ", t).strip().rstrip(".")
    t = " ".join(w if w.isupper() or (w[:1].isupper()) else (w.capitalize() if len(w) > 3 else w) for w in t.split())
    tails = TITLE_TAILS.get(lang, TITLE_TAILS["en"])
    return (t[:1].upper() + t[1:])[:AIM - 2] + tails[cid % len(tails)]


def film_description(script: dict, photos: list, fmt: str, dish: str) -> str:
    from .metadata import _cut

    lines = script.get("lines") or []
    body = " ".join(x["text"] for x in lines[:3])
    tag = re.sub(r"\W", "", (dish or "food").lower())
    hashtags = (["#shorts"] if fmt == "short" else []) + ["#indianfood", "#foodhistory", f"#{tag}", "#foodstory"]
    parts = [body, "", " ".join(dict.fromkeys(hashtags)), "", fp.description_credits(photos), "",
             "Narration: neural text-to-speech voice. Sound effects made in code; no music used. "
             "Film engine: cinematic-skill by exploraX (MIT)."]
    return _cut("\n".join(parts).strip(), 4900)


def film_tags(dish: str, topic: str) -> list[str]:
    from .metadata import tag_chars

    base = [dish, f"{dish} history", f"{dish} story", "indian food", "food history", "indian food history", "street food",
            "food story", topic.lower()]
    out, seen = [], set()
    for t in base:
        t = (t or "").strip()
        if not t or t.lower() in seen or tag_chars(out + [t]) > 480:
            continue
        seen.add(t.lower())
        out.append(t)
    return out


class Refused(ValueError):
    pass


def check_photos(photos, frames: list | None = None) -> list[dict]:
    """Every picture must have a free licence, or be one of the frames of the channel's own licensed clips that the
    server offered for this film (frames: kw["film"]["frames"]), with that clip's credit."""
    if not isinstance(photos, list) or not photos:
        raise Refused("no photo credits were sent")
    offered = {(str(x.get("credit") or ""), str(x.get("source") or "")) for x in (frames or [])}
    out = []
    for p in photos[:60]:
        if not isinstance(p, dict):
            raise Refused("a photo record is broken")
        lic, credit = str(p.get("license") or ""), str(p.get("credit") or "")
        own = bool(p.get("own_clip"))
        if own:
            if not credit or (credit, str(p.get("source") or "")) not in offered:
                raise Refused(f"photo {p.get('id')} claims to be a frame of the channel's own clip, but no such frame was offered")
        elif not re.search(r"public domain|^pd\b|^pd-|cc0|cc[- ]by(?!.*\bnc\b)(?!.*\bnd\b)", lic, re.I):
            raise Refused(f"photo {p.get('id')} has a licence that is not free ({lic or 'none'})")
        out.append({k: str(p.get(k) or "")[:300] for k in ("id", "what", "credit", "license", "license_url", "source")}
                   | {"own_clip": own, "kind": "video" if p.get("kind") == "video" else "photo"})
    return out


def thumb_dir(cid: int) -> Path:
    return Path(DATA_DIR) / "clips" / str(cid) / "thumbs"


def _save_thumbs(cid: int, thumbs) -> int:
    """The helper's three thumbnail pictures (frames of the real footage, or photos): kept as t0..t2.jpg."""
    from io import BytesIO

    from PIL import Image

    d = thumb_dir(cid)
    d.mkdir(parents=True, exist_ok=True)
    n = 0
    for data in (thumbs or [])[:3]:
        if not data or len(data) > 6 * 1024 * 1024:
            continue
        try:
            im = Image.open(BytesIO(data)).convert("RGB")
        except Exception:  # noqa: BLE001  (not a picture)
            continue
        im.thumbnail((1920, 1920))
        im.save(d / f"t{n}.jpg", quality=90)
        n += 1
    return n


def thumb_words_default(script: dict, lang: str) -> str:
    """2-4 big words for the thumbnail: the hook's words on screen (the opening question)."""
    first = (script.get("lines") or [{}])[0]
    words = (first.get("typed") or "").split() or (first.get("text") or "").split()[:4]
    return " ".join(words[:4])[:40]


def deliver(cid: int, file, meta_raw: str, thumbs: list | None = None) -> dict:
    from .ingest import stream_seconds

    try:
        meta = json.loads(meta_raw or "{}")
    except ValueError:
        raise Refused("the film's details are not readable")
    with SessionLocal() as s:
        c0 = s.get(Clip, cid)
        f0 = (c0.kw.get("film") or {}) if c0 is not None and isinstance(c0.kw, dict) else {}
        frames = list(f0.get("frames") or []) + list(f0.get("footage") or [])
    photos = check_photos(meta.get("photos"), frames)
    script = meta.get("script") if isinstance(meta.get("script"), dict) else {}
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            raise LookupError("not a film")
        f = dict(c.kw["film"])
        if f.get("state") not in WAITING or c.status != "draft":
            raise LookupError(f"this film is not waiting ({f.get('state')}, {c.status})")
        fmt, dish, lang = f["format"], f.get("dish") or "", f.get("lang") or "en"
    dest = Path(DATA_DIR) / "clips" / str(cid) / "src" / "film.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name("film.part")
    size = 0
    with open(tmp, "wb") as out:
        while chunk := file.read(1024 * 1024):
            size += len(chunk)
            if size > 900 * 1024 * 1024:
                out.close()
                tmp.unlink(missing_ok=True)
                raise Refused("the film file is too large")
            out.write(chunk)
    secs = stream_seconds(tmp, "v:0")
    if secs < 5:
        tmp.unlink(missing_ok=True)
        raise Refused("the film file is not a video")
    tmp.replace(dest)
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        p = s.get(Project, c.project_id)
        f = dict(c.kw["film"])
        title = film_title(script, f["topic"], lang, cid)
        desc = film_description(script, photos, fmt, dish)
        tags = film_tags(dish or f["topic"], f["topic"])
        hook_text = ((script.get("lines") or [{}])[0].get("typed") or dish or f["topic"]).upper()[:60]
        n_thumbs = _save_thumbs(cid, thumbs)
        watch = [r for r in (meta.get("watch") or []) if isinstance(r, dict)][:12]
        f.update(state="approve" if f.get("ask") else "made", lease=None, made_at=_iso(utcnow()), photos=photos, script=script,
                 timing=meta.get("timing") if isinstance(meta.get("timing"), dict) else None,
                 structure=script.get("structure") or f.get("structure"), story=str(meta.get("story") or script.get("story") or "")[:500],
                 render_s=meta.get("render_s"), total_s=meta.get("total_s"), review=meta.get("review"), seconds=round(secs, 2),
                 source=script.get("source"), size=meta.get("size"), watch=watch,
                 footage_s=meta.get("footage_s") if isinstance(meta.get("footage_s"), dict) else None,
                 times=meta.get("times") if isinstance(meta.get("times"), dict) else None, shots=meta.get("shots"),
                 dish=_dish_view(meta.get("dish")), thumb_n=n_thumbs, thumb_pick=0,
                 thumb_words=thumb_words_default(script, lang), kw_done=False,
                 voice_used=str(meta.get("voice") or f.get("voice") or "")[:80],  # (the standard voice after a saved-voice timeout)
                 thumb_credits=[{k: str(x.get(k) or "")[:300] for k in ("source", "credit", "kind")}
                                for x in (meta.get("thumbs") or [])[:3] if isinstance(x, dict)])
        c.kw = {**c.kw, "film": f}
        c.end, c.title, c.description, c.tags, c.thumb_text = round(secs, 2), title, desc, tags, hook_text
        c.autoqueue = not f.get("ask")  # asked first: it waits as "rendered" for Upload / Discard
        p.title, p.description, p.tags, p.duration = title, desc, tags, round(secs, 2)
        s.commit()
    if str(script.get("topic") or "").startswith("The stories of"):  # a long film of three stories: none of them again soon
        for sd in fp.SEEDS:
            if sd["dish"] != dish and sd["dish"] in script["topic"]:
                _remember_topic(sd["topic"], sd["dish"], cid, utcnow())
    _note(last={"cid": cid, "title": title, "at": _iso(utcnow()), "render_s": meta.get("render_s")},
          last_structure=script.get("structure") or f.get("structure"))
    from .jobs import executor
    from .render import run_render

    if needs_youtube(f):
        try:  # the helper downloaded the channel's videos from YouTube for it: downloads work (ends a bot-check series)
            from . import botpause

            botpause.success()
        except Exception:  # noqa: BLE001
            pass
    executor.submit(run_render, cid)  # by its usual name (the watchdog sees it); render.run_render comes to run() here
    return {"ok": True, "seconds": round(secs, 2)}


def apply_keywords(s, c, p) -> None:
    """Title, description and tags from the phrases people type in YouTube search (keywords.plan: the clip pipeline's
    own choice of phrases, YouTube's suggestion list, no Data API quota), in the film's language. The title is the hook
    style around the lead phrase; the chosen phrases are kept in Clip.kw (shown on the card)."""
    from . import keywords as kwm
    from .metadata import MAX_HASHTAGS, _cut, _fit_tags, tag_chars

    f = dict(c.kw["film"])
    script = f.get("script") or {}
    lang = f.get("lang") or "en"
    dish = f.get("dish") or fp.dish_of(f.get("topic", "")) or ""
    base = f"{dish} history" if dish else (f.get("topic") or "")
    plan = kwm.plan(base, tags=[t for t in [dish, f"{dish} history", f"{dish} story", "indian food history", "street food"] if t.strip()],
                    hint=base, lang=lang if lang in kwm.LANGS else "en", depth="clip")
    lead = (plan.get("lead") or "").strip()
    hook = thumb_words_default(script, lang)
    tails = TITLE_TAILS.get(lang, TITLE_TAILS["en"])
    if lead:
        small = {"in", "of", "ka", "ki", "ke", "the", "a", "and", "se"}
        nice = " ".join(w.capitalize() if w.isascii() and (k == 0 or w.lower() not in small) else w
                        for k, w in enumerate(lead.split()))
        title = f"{nice} | {hook}" if hook and len(nice) + len(hook) + 3 <= 66 else nice
        title = (title[:68] + tails[c.id % len(tails)]).strip()
    else:
        title = c.title or film_title(script, f.get("topic", ""), lang, c.id)
    top = [x for x in (plan.get("top") or []) if x][:3]
    lines = script.get("lines") or []
    intro = (" · ".join(top) + "\n\n") if top else ""
    shorts = (c.aspect == "9:16")
    tag = re.sub(r"\W", "", (dish or "food").lower())
    hashtags = list(dict.fromkeys((["shorts"] if shorts else []) + [h for h in (plan.get("hashtags") or [])][:3]
                                  + ["indianfood", "foodhistory", tag]))[:MAX_HASHTAGS]
    body = " ".join(x["text"] for x in lines[:3])
    desc = _cut((intro + body + "\n\n" + " ".join("#" + h for h in hashtags) + "\n\n"
                 + fp.description_credits(f.get("photos") or []) + "\n\nNarration: a text-to-speech voice. Sound effects made in code; "
                 "no music. Footage and photos: the creators credited above (free licences or their permission).").strip(), 4900)
    ranked = [i["k"] for i in plan.get("items") or []]
    tags = _fit_tags(ranked, [])
    for x in film_tags(dish or f.get("topic", ""), f.get("topic", "")):
        if x.lower() not in {y.lower() for y in tags} and tag_chars(tags + [x]) <= 480:
            tags.append(x)
    c.title, c.description, c.tags = title[:100], desc, tags
    p.title, p.description, p.tags = c.title, desc, tags
    f["kw_done"] = True
    c.kw = {**c.kw, **{k: plan.get(k) for k in ("at", "lead", "top", "hashtags", "items", "net", "topic") if k in plan},
            "lang": lang, "film": f}


def film_thumb(c, p, pick: int | None = None, words: str | None = None) -> Path:
    """The film's thumbnail: one of its own three pictures (the sharpest, most colourful real food frames) with 2-4 big
    hook words, drawn by the thumbnail designer (app/thumbdesign.py: no AI, libass shapes Devanagari)."""
    from PIL import Image

    from . import thumbdesign

    f = c.kw["film"]
    pick = int(f.get("thumb_pick") or 0) if pick is None else int(pick)
    src = thumb_dir(c.id) / f"t{pick}.jpg"
    if not src.exists():
        src = thumb_dir(c.id) / "t0.jpg"
    words_l = (f.get("thumb_words") if words is None else words or "").split()[:4]
    W, H = (1080, 1920) if c.aspect == "9:16" else (1280, 720)
    work = Path(DATA_DIR) / "clips" / str(c.id)
    out = thumbdesign.compose(Image.open(src).convert("RGB"), W, H, words_l, True, c.id % 4, None, 1.0, work, work / "thumb.jpg")
    return Path(out)


def set_thumb(cid: int, pick: int | None, words: str | None) -> dict:
    """The owner picks another picture or edits the words, before the upload (a film on YouTube is not changed from
    here: its thumbnail goes up once with the video, like a clip's, and waits out YouTube's daily limit the same way)."""
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            raise LookupError("not a film")
        if c.youtube_id or c.status in ("uploading", "uploaded"):
            raise ValueError("This film is already on YouTube; its thumbnail is not changed from here.")
        f = dict(c.kw["film"])
        n = int(f.get("thumb_n") or 0)
        if not n:
            raise ValueError("This film has no pictures for a thumbnail yet.")
        if pick is not None:
            if not 0 <= int(pick) < n:
                raise ValueError("No such picture.")
            f["thumb_pick"] = int(pick)
        if words is not None:
            w = re.sub(r"\s+", " ", words).strip()
            if not 1 <= len(w.split()) <= 4 or len(w) > 40:
                raise ValueError("Use 1-4 words (40 letters at most).")
            f["thumb_words"] = w
        c.kw = {**c.kw, "film": f}
        p = s.get(Project, c.project_id)
        c.thumb_path = str(film_thumb(c, p))
        c.thumb_style, c.thumb_custom = "film", False
        s.commit()
        return thumb_view(c)


def thumb_view(c) -> dict:
    f = c.kw["film"]
    n = int(f.get("thumb_n") or 0)
    return {"id": c.id, "pick": f.get("thumb_pick", 0), "words": f.get("thumb_words", ""),
            "choices": [f"/api/films/{c.id}/thumbcand/{k}" for k in range(n)],
            "thumb": f"/api/clips/{c.id}/thumbnail" if c.thumb_path and Path(c.thumb_path).exists() else None,
            "editable": not (c.youtube_id or c.status in ("uploading", "uploaded"))}


def upload_ok(s, c) -> bool:
    """scheduler._process_queue, right before the upload: the switch is on, and an ask-first film has the owner's OK."""
    if not allowed():
        if c.error != SWITCHED_OFF:
            c.error = SWITCHED_OFF
            s.commit()
        return False
    if (c.kw.get("film") or {}).get("state") == "approve":  # (should never be queued; never uploaded without the OK)
        c.status, c.autoqueue = "rendered", False
        s.commit()
        return False
    why = film_sources_blocked(s, c)  # re-checked right before the upload: a strike may have come after the film was made
    if why:
        from . import strikes

        c.held_was, c.status, c.autoqueue, c.error = c.status, strikes.HELD, False, FILM_HELD.format(why=why)
        s.commit()
        return False
    return True


SWITCHED_OFF = "Waits: cinematic films are switched off for this account (it goes up when they are switched on again)."


def is_long_film(c) -> bool:
    """A 16:9 film counts as the day's long video (never on the same Pacific day as the weekly compilation)."""
    return is_film(c) and (c.kw["film"].get("format") == "long")


# ---------------------------------------------------------------- finishing (render.run_render -> here)
def film_file(cid: int) -> Path:
    return Path(DATA_DIR) / "clips" / str(cid) / "src" / "film.mp4"


def run(cid: int):
    """Finish a delivered film like any clip: thumbnail, the like & subscribe sticker, queued. A film still waiting for
    the helper PC is left alone (a restart or a "render again" lands here too)."""
    from .render import apply_short_cover

    src = film_file(cid)
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None:
            return
        if not src.exists():  # not made yet. "Retry failed" / "render again" set it to rendering: back to waiting
            if c.status == "rendering":
                f = dict(c.kw["film"])
                if f.get("state") not in OPEN:
                    f.update(state="wanted", tries=0, lease=None)
                c.kw = {**c.kw, "film": f}
                c.status, c.error, c.autoqueue = "draft", None, not f.get("ask")
                s.commit()
            return
        res = s.execute(update(Clip).where(Clip.id == cid, Clip.status.notin_(["uploading", "uploaded", "held"]))
                        .values(status="rendering", error=None))
        s.commit()
        if res.rowcount != 1:
            return
        s.refresh(c)
        p = s.get(Project, c.project_id)
        work = Path(DATA_DIR) / "clips" / str(cid)
        extra = {}
        try:
            shutil.copyfile(src, work / "body.tmp.mp4")
            (work / "body.tmp.mp4").replace(work / "body.mp4")
            shutil.copyfile(work / "body.mp4", work / "out.tmp.mp4")  # the thumbnail designer reads frames from out.mp4
            (work / "out.tmp.mp4").replace(work / "out.mp4")
            c.output_path = extra["output_path"] = str(work / "out.mp4")
            try:  # the phrases people type in YouTube search (no YouTube quota: the suggestion list, app/keywords.py)
                if not c.kw["film"].get("kw_done"):
                    apply_keywords(s, c, p)
                    extra.update(title=c.title, description=c.description, tags=c.tags)
            except Exception:  # noqa: BLE001  (the film keeps its plain title)
                log.exception("film %s: keywords", cid)
            if not c.thumb_custom and (thumb_dir(cid) / "t0.jpg").exists():
                try:  # the film's own best food frame + the hook's words (never a title card, never a generated picture)
                    c.thumb_path = str(film_thumb(c, p))
                    c.thumb_style = "film"
                    extra.update(thumb_path=c.thumb_path, thumb_note=None, thumb_style="film")
                except Exception as te:  # noqa: BLE001
                    extra["thumb_note"] = f"Thumbnail could not be made: {str(te)[:150]}"
            elif not c.thumb_custom:
                try:
                    from .thumbs import make_thumbnail

                    c.thumb_path = str(make_thumbnail(c, p))
                    extra.update(thumb_path=c.thumb_path, thumb_note=None, thumb_style=c.thumb_style)
                except Exception as te:  # noqa: BLE001
                    extra["thumb_note"] = f"Thumbnail could not be made: {str(te)[:150]}"
            apply_short_cover(c)  # short_cover is off for films: only the like & subscribe sticker (or a plain copy)
            if not (work / "out.mp4").exists():
                shutil.copyfile(work / "body.mp4", work / "out.mp4")
            extra["sub_anim_v"] = c.sub_anim_v
            final, error = ("queued" if (c.autoqueue and c.title and c.description and c.publish_at
                                           and c.kw["film"].get("state") != "approve") else "rendered"), None
        except Exception as e:  # noqa: BLE001
            final, error = "failed", f"The film could not be finished: {str(e)[:300]}"
            extra["output_path"] = None
        s.execute(update(Clip).where(Clip.id == cid, Clip.status == "rendering").values(status=final, error=error, **extra))
        s.commit()
    if final in ("queued", "rendered"):
        try:
            from .quality import after_render

            after_render(cid)
        except Exception:  # noqa: BLE001
            log.exception("film %s: quality check", cid)


# ---------------------------------------------------------------- the card
def status() -> dict:
    cfg = settings()
    now = utcnow()
    ok, why = helper_ready()
    out = {**cfg, "allowed": allowed(), "helper": {"ready": ok, "why": why}, "films": [], "next": {},
           "state": {k: v for k, v in _state().items() if k in ("skipped", "planned", "last", "last_structure")},
           "topics_used": len(used_topics(now))}
    from .tts import VOICES

    out["voices"] = VOICES
    out["omni_voices"] = omni_voices()  # the owner's saved voices: only in the owner's copy, only when the helper has them
    out["per_day_now"], out["per_day_why"] = per_day_now(cfg)
    out["queue"] = queue()
    out["day_budget_h"] = round(DAY_BUDGET_S / 3600, 1)
    nt = pick_topic(now)
    out["next_topic"] = nt["topic"] if nt else None
    with SessionLocal() as s:
        did = dest_for(s, cfg)
        d = s.get(Destination, did) if did else None
        out["dest"] = {"id": did, "name": d.name if d else None}
        out["dests"] = [{"id": x.id, "name": x.name} for x in s.query(Destination).order_by(Destination.id)]
        rows = films(s)
        taken = {c.kw["film"].get("target") for c in rows}
        for fmt in ("short", "long"):
            nxt = [t for t in targets(cfg, fmt, now, NOW_AHEAD, ahead=timedelta(0)) if _iso(t) not in taken]
            out["next"][fmt] = _iso(nxt[0]) if nxt else None
        for c in reversed(rows[-8:]):
            f = c.kw["film"]
            has_video = bool(c.output_path and Path(c.output_path).exists())
            out["films"].append({"id": c.id, "title": c.title, "topic": f.get("topic"), "format": f.get("format"),
                                 "status": c.status, "state": f.get("state"), "publish_at": _iso(c.publish_at),
                                 "made_at": f.get("made_at"), "render_s": f.get("render_s"), "seconds": f.get("seconds"),
                                 "structure": (fp.STRUCTURES.get(f.get("structure") or "") or {}).get("name"),
                                 "error": c.error, "youtube_id": c.youtube_id, "tries": f.get("tries"),
                                 "video": f"/api/clips/{c.id}/video" if has_video else None,
                                 "story": bool(f.get("script") or f.get("draft")), "ask": bool(f.get("ask")),
                                 "typed": bool(f.get("typed")), "stage": STAGES.get(f.get("state") or "", f.get("state")),
                                 "progress": f.get("progress") if f.get("state") in ("making", "story_making") else None,
                                 "review": f.get("state") == "review", "approve": f.get("state") == "approve",
                                 "watch": f.get("watch") or [], "footage_s": f.get("footage_s"), "times": f.get("times"),
                                 "phrases": [i.get("k") for i in (c.kw.get("items") or [])[:8] if isinstance(i, dict)],
                                 "lead": c.kw.get("lead"), "voice": f.get("voice_used") or f.get("voice"), "dish": f.get("dish"),
                                 "next_topic": f.get("next_topic") if f.get("state") == "no_footage" else None,
                                 "thumb": thumb_view(c) if f.get("thumb_n") else None})
    return out


def new_typed(topic: str, fmt: str = "short", lang: str = "") -> dict:
    """The owner typed a topic: a film about it. With "Ask me before making" (ask_typed) the story comes back to the
    card first and the finished film waits for Upload; without it, it is made and scheduled like an automatic one."""
    topic = re.sub(r"\s+", " ", topic or "").strip()
    if len(topic) < 3 or len(topic) > 120 or not re.search(r"[A-Za-z\u0900-\u097F]{3}", topic):
        raise ValueError("Type a food topic of 3-120 characters, e.g. “the story of biryani”.")
    cfg = settings()
    fmt = fmt if fmt in fp.FORMATS else "short"
    if cfg["ask_typed"]:
        return plan(fmt, None, "typed", cfg, topic_text=topic, lang=lang, ask=True)
    ok, why = helper_ready()
    if not ok:  # it would take a Short's day at once: only when the helper PC can make it
        raise ValueError(f"The helper PC is not ready for films ({why}). Switch 'Ask me before making' on, or start the helper.")
    now = utcnow()
    with SessionLocal() as s:
        taken = {c.kw["film"].get("target") for c in films(s)}
    t = next((x for x in targets(cfg, fmt, now, NOW_AHEAD, ahead=timedelta(hours=6)) if _iso(x) not in taken),
             (now + timedelta(days=1)).replace(minute=0, second=0, microsecond=0))
    return plan(fmt, t, "typed", cfg, topic_text=topic, lang=lang, ask=False)


def draft_view(cid: int) -> dict:
    """Everything the card shows before a film is made: the one-line story, every line with what the camera shows,
    its photo choices (thumbnail, credit, licence), the key word and the sound, the estimated length, a voice sample."""
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            raise LookupError("not a film")
        f = c.kw["film"]
    d = f.get("draft") or {}
    sc = d.get("script") or {}
    sd = story_dir(cid)
    rows = []
    for i, x in enumerate(sc.get("lines") or []):
        cands = (d.get("candidates") or [])[i] if i < len(d.get("candidates") or []) else []
        rows.append({"i": i, "text": x.get("text", ""), "typed": x.get("typed", ""), "key": x.get("key", ""),
                     "beat": x.get("beat", ""), "camera": x.get("shows") or x.get("camera", ""), "sound": x.get("sound", ""),
                     "place": x.get("place", ""), "choice": (d.get("choice") or [None] * 99)[i] if i < len(d.get("choice") or []) else None,
                     "photos": [{"k": k, "thumb": f"/api/films/{cid}/photo/{i}/{k}" if (sd / f"p{i}_{k}.jpg").exists() else None,
                                 "what": p.get("what") or p.get("title", "")[5:80], "credit": p.get("credit", ""),
                                 "license": p.get("license", ""), "source": p.get("source", ""), "own_clip": p.get("own_clip")}
                                for k, p in enumerate(cands)]})
    return {"id": cid, "state": f.get("state"), "stage": STAGES.get(f.get("state") or "", f.get("state")),
            "progress": f.get("progress"), "topic": f.get("topic"), "format": f.get("format"), "lang": f.get("lang"),
            "voice": f.get("voice"), "title": sc.get("title"), "story": sc.get("story", ""),
            "structure": (fp.STRUCTURES.get(sc.get("structure") or "") or {}).get("name", ""), "source": sc.get("source"),
            "est": d.get("est"), "voice_url": f"/api/films/{cid}/voice" if (sd / "voice.mp3").exists() else None,
            "voices": (["omni:" + v for v in omni_voices()] if (f.get("lang") == "hi") else []),
            "lines": rows, "ask": bool(f.get("ask")), "dish": d.get("dish"), "dish_name": f.get("dish") or "",
            "next_topic": ((pick_topic(utcnow(), avoid={f.get("topic") or ""}) or {}).get("topic")
                           if (d.get("dish") or {}).get("ok") is False else None), "watch": d.get("watch") or fp.watch_check(sc) if sc.get("lines") else []}


def story(cid: int, prompts: bool) -> dict:
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            raise LookupError("not a film")
        f = c.kw["film"]
    script = f.get("script")
    if not script:  # not made yet: the plan so far (the fallback story of its topic)
        script = fp.fallback_script(f["topic"], f.get("lang") or "en", f["format"], f.get("structure") or "")
    return {"id": cid, "made": bool(f.get("script")), **fp.story_export(script, f.get("timing"), f["format"], prompts)}


def router():
    from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
    from fastapi.responses import FileResponse
    from pydantic import BaseModel

    r = APIRouter()

    class FilmsIn(BaseModel):
        on: bool | None = None
        shorts_per_week: int | None = None
        long_per_month: int | None = None
        lang: str | None = None
        voice: str | None = None
        dest_id: int | None = None
        hour: int | None = None
        long_hour: int | None = None
        ask_typed: bool | None = None
        ask_auto: bool | None = None
        per_day: int | None = None
        hour2: int | None = None
        voice_mode: str | None = None

    class QueueIn(BaseModel):
        action: str = "add"
        topic: str = ""
        index: int = -1

    class NowIn(BaseModel):
        format: str = "short"

    class FailIn(BaseModel):
        error: str = ""

    class TypedIn(BaseModel):
        topic: str = ""
        format: str = "short"
        lang: str = ""

    class DraftIn(BaseModel):
        lines: list | None = None
        choice: list | None = None
        action: str = "save"
        voice: str | None = None

    class ProgressIn(BaseModel):
        stage: str = ""
        pct: float | None = None

    def _helper(request: Request) -> int:
        from . import workers

        if getattr(request.state, "ticket", None) is not None or request.headers.get("x-job-ticket") is not None:
            raise HTTPException(403, "This job ticket is not valid")  # films are only made by the account's own helper
        found = workers.authenticate(request.headers.get("x-worker-token", ""))
        if not found:
            raise HTTPException(401, "Unknown helper")
        if not found[1]:
            raise HTTPException(403, "Waiting for approval in the dashboard")
        return found[0]

    @r.get("/api/settings/films")
    def films_get():
        return status()

    @r.post("/api/settings/films")
    def films_set(body: FilmsIn):
        save(**body.model_dump())
        return status()

    @r.post("/api/films/now")
    def films_now(body: NowIn | None = None):
        from . import acl

        acl.need("clips.create")
        if not settings()["on"]:
            raise HTTPException(409, "Switch cinematic films on first.")
        fmt = body.format if body and body.format in fp.FORMATS else "short"
        res = make_now(fmt)
        if res.get("skipped"):
            raise HTTPException(409, res["skipped"])
        return {**res, "status": status()}

    @r.post("/api/films/draft")
    def films_typed(body: TypedIn):
        from . import acl

        acl.need("clips.create")
        if not allowed():
            raise HTTPException(403, acl.message(PERM))
        try:
            res = new_typed(body.topic, body.format, body.lang)
        except ValueError as e:
            raise HTTPException(400, str(e))
        if res.get("skipped"):
            raise HTTPException(409, res["skipped"])
        return {**res, "status": status()}

    @r.get("/api/films/{cid}/draft")
    def films_draft(cid: int):
        try:
            return draft_view(cid)
        except LookupError as e:
            raise HTTPException(404, str(e))

    @r.post("/api/films/{cid}/draft")
    def films_draft_save(cid: int, body: DraftIn):
        if body.action not in ("save", "make", "rewrite"):
            raise HTTPException(400, "action: save, make or rewrite")
        try:
            save_draft(cid, body.lines, body.choice, body.action, body.voice)
        except LookupError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return draft_view(cid)

    @r.get("/api/films/{cid}/photo/{i}/{k}")
    def films_photo(cid: int, i: int, k: int):
        p = story_dir(cid) / f"p{int(i)}_{int(k)}.jpg"
        if not p.exists():
            raise HTTPException(404, "No such picture")
        return FileResponse(p, media_type="image/jpeg")

    @r.get("/api/films/{cid}/voice")
    def films_voice(cid: int):
        p = story_dir(cid) / "voice.mp3"
        if not p.exists():
            raise HTTPException(404, "No voice sample")
        return FileResponse(p, media_type="audio/mpeg")

    @r.post("/api/films/{cid}/approve")
    def films_approve(cid: int):
        from . import acl

        acl.need("clips.approve")
        try:
            return {**approve(cid), "status": status()}
        except LookupError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))

    @r.post("/api/films/{cid}/discard")
    def films_discard(cid: int):
        from . import acl

        acl.need("clips.discard")
        try:
            return {**discard(cid), "status": status()}
        except LookupError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))

    @r.post("/api/worker/film-story/{cid}")
    async def worker_film_story(cid: int, request: Request):
        _helper(request)
        upload_gate(request, cid, STORY_MAX)  # size and free disk BEFORE anything is read
        form = await request.form()
        files = {}
        for key, v in form.multi_items():
            if key == "pics" and hasattr(v, "read") and len(files) < 40:
                data = await v.read(PIC_MAX + 1)
                if len(data) <= PIC_MAX:
                    files[str(v.filename or "")] = data
        try:
            return deliver_story(cid, str(form.get("meta") or "{}"), files)
        except Refused as e:
            failed(cid, str(e))
            raise HTTPException(422, str(e))
        except LookupError as e:
            raise HTTPException(409, str(e))

    @r.post("/api/worker/film-progress/{cid}")
    def worker_film_progress(cid: int, body: ProgressIn, request: Request):
        _helper(request)
        return progress(cid, body.stage, body.pct)

    @r.get("/api/films/queue")
    def films_queue():
        return {"queue": queue()}

    @r.post("/api/films/queue")
    def films_queue_edit(body: QueueIn):
        try:
            return {"queue": queue_edit(body.action, body.topic, body.index), "status": status()}
        except ValueError as e:
            raise HTTPException(400, str(e))

    @r.get("/api/films/{cid}/story")
    def films_story(cid: int, prompts: int = Query(0)):
        try:
            return story(cid, bool(prompts))
        except LookupError as e:
            raise HTTPException(404, str(e))

    class ThumbIn(BaseModel):
        pick: int | None = None
        words: str | None = None

    @r.get("/api/films/{cid}/thumbcand/{k}")
    def films_thumbcand(cid: int, k: int):
        p = thumb_dir(cid) / f"t{int(k)}.jpg"
        if not p.exists():
            raise HTTPException(404, "No such picture")
        return FileResponse(p, media_type="image/jpeg")

    @r.post("/api/films/{cid}/thumb")
    def films_thumb(cid: int, body: ThumbIn):
        from . import acl

        acl.need("clips.thumbnail")
        try:
            return set_thumb(cid, body.pick, body.words)
        except LookupError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))

    @r.post("/api/worker/film/{cid}")
    async def worker_film(cid: int, request: Request):
        _helper(request)
        upload_gate(request, cid, FILM_MAX)  # size and free disk BEFORE anything is read
        form = await request.form()
        up = form.get("file")
        if up is None or not hasattr(up, "read"):
            raise HTTPException(422, "no film file")
        thumbs = []
        for key, v in form.multi_items():
            if key == "thumbs" and hasattr(v, "read") and len(thumbs) < 3:
                data = await v.read(PIC_MAX + 1)
                if len(data) <= PIC_MAX:
                    thumbs.append(data)
        try:
            return deliver(cid, up.file, str(form.get("meta") or "{}"), thumbs)
        except Refused as e:
            failed(cid, str(e))
            raise HTTPException(422, str(e))
        except LookupError as e:
            raise HTTPException(409, str(e))

    @r.post("/api/worker/film-fail/{cid}")
    def worker_film_fail(cid: int, body: FailIn, request: Request):
        _helper(request)
        return failed(cid, body.error[:1000])

    @r.get("/api/worker/film-frame/{cid}/{n}")
    def worker_film_frame(cid: int, n: int, request: Request):
        _helper(request)
        p = frame_file(cid, n)
        if p is None:
            raise HTTPException(404, "No such picture")
        return FileResponse(p, media_type="image/jpeg")

    return r
