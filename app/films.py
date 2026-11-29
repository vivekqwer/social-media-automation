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
DEFAULTS = {"on": True, "shorts_per_week": 3, "long_per_month": 2, "lang": "auto", "voice": "", "dest_id": 0,
            "hour": 19, "long_hour": 12}
REPEAT_DAYS = 90
BUILD_AHEAD = timedelta(days=3)  # planned at most this long before its publish time
MIN_AHEAD = timedelta(hours=8)  # ...and at least this long (the helper needs time)
NOW_AHEAD = timedelta(days=14)
LEASE = timedelta(minutes=45)  # renewed on every poll while the helper says "busy:<clip>" (a long film takes hours)
MAX_TRIES = 3
GIVE_UP = timedelta(hours=2)
LATE_DAYS = 7
HELPER_FRESH = timedelta(minutes=30)
WAITING = ("wanted", "making")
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
            "lang": v.get("lang") if v.get("lang") in ("auto", "en", "hinglish") else "auto", "voice": voice,
            "dest_id": num(v.get("dest_id"), 0, 10 ** 9, 0), "hour": num(v.get("hour"), 0, 23, 19),
            "long_hour": num(v.get("long_hour"), 0, 23, 12)}


def settings() -> dict:
    v = _load(KEY, {})
    out = {**DEFAULTS, "on": _default_on()}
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
    return "hinglish" if d is not None and d.title_lang in ("hinglish", "hi") else "en"


# ---------------------------------------------------------------- when
def targets(cfg: dict, fmt: str, now: datetime, until: timedelta, ahead: timedelta = MIN_AHEAD) -> list[datetime]:
    """Publish times (naive UTC) of films of this format between now + ahead and now + until."""
    loc = now.replace(tzinfo=timezone.utc).astimezone(IST)
    out = []
    if fmt == "short":
        n = cfg["shorts_per_week"]
        days = sorted({(1 + k * 7 // n) % 7 for k in range(n)}) if n else []
        hour = cfg["hour"]
        for k in range(until.days + 9):
            day = (loc + timedelta(days=k)).replace(hour=hour, minute=0, second=0, microsecond=0)
            if day.weekday() in days:
                out.append(day)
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


def place(s, dest_id: int, target: datetime) -> dict:
    """The publish slot: longvideo.place (the Pacific day keeps quota.capacity(); a Short of that day moves to the end
    of its line when the day is full) — and never two films on one Pacific day."""
    from . import longvideo, quota

    for k in range(LATE_DAYS + 1):
        res = longvideo.place(s, dest_id, target + timedelta(days=k))
        if res.get("skipped"):
            return res
        pday = quota.pt_day_of(res["slot"])
        clash = [c for c in films(s) if c.id and c.publish_at and c.status != "failed" and quota.pt_day_of(c.publish_at) == pday]
        if not clash:
            res["late_days"] = res.get("late_days", 0) + k
            return res
        s.rollback()
    return {"skipped": "every day of the next week already has a film"}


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


def pick_topic(now: datetime, avoid: set | None = None) -> dict | None:
    """{"topic", "dish", "why"}: a trending dish first, then the seeded stories, then other dishes; never one used in
    the last REPEAT_DAYS days (by topic and by dish)."""
    used = used_topics(now)
    bad_t = {fp.norm_topic(r.get("topic")) for r in used} | {fp.norm_topic(x) for x in (avoid or set())}
    bad_d = {r.get("dish") for r in used if r.get("dish")}
    for d in _trending_dishes():
        t = fp.topic_for_dish(d)
        if d not in bad_d and fp.norm_topic(t) not in bad_t:
            return {"topic": t, "dish": d, "why": "trending"}
    for sd in fp.SEEDS:
        if sd["dish"] not in bad_d and fp.norm_topic(sd["topic"]) not in bad_t:
            return {"topic": sd["topic"], "dish": sd["dish"], "why": "seeded story"}
    for d in fp.DISHES:
        t = fp.topic_for_dish(d)
        if d not in bad_d and fp.norm_topic(t) not in bad_t:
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
    from .longvideo import _licensed
    from .metadata import LICENSE_LINE

    out = []
    rows = (s.query(Clip, Project).join(Project, Project.id == Clip.project_id)
            .filter(Clip.destination_id == dest_id, Clip.status.in_(["queued", "rendered", "uploaded"]),
                    Project.mode.in_(["cc", "permission"])).order_by(Clip.id.desc()).limit(200).all())
    rows.sort(key=lambda cp: 0 if dish and dish in (cp[1].title or "").lower() else 1)
    for c, p in rows:
        if len(out) >= 4:
            break
        if not _licensed(p):
            continue
        src = next((x for x in (Path(DATA_DIR) / "clips" / str(c.id) / "body.mp4", Path(c.output_path or "")) if str(x) and x.exists()), None)
        if src is None:
            continue
        link = f"https://youtu.be/{p.video_id}" if p.video_id else (p.url or "")
        out.append({"clip": c.id, "t": round(max(1.0, ((c.end or 0) - (c.start or 0)) / 2), 2), "what": (p.title or "")[:80],
                    "credit": f"{p.channel or 'the creator'} ({link})", "license": LICENSE_LINE.get(p.mode, "")[:160],
                    "source": link})
    return out


def plan(fmt: str, target: datetime, by: str = "timed", cfg: dict | None = None) -> dict:
    cfg = cfg or settings()
    now = utcnow()
    with SessionLocal() as s:
        did = dest_for(s, cfg)
        if did is None:
            return {"skipped": "connect a YouTube channel first"}
        topic = pick_topic(now)
        if topic is None:
            return {"skipped": f"every topic was used in the last {REPEAT_DAYS} days"}
        placed = place(s, did, target)
        if placed.get("skipped"):
            s.rollback()
            _note(skipped=f"Film for {_iso(target)[:10]} skipped: {placed['skipped']}", tried=_iso(now))
            return {"skipped": placed["skipped"]}
        lang = lang_for(s, did, cfg)
        voice = cfg["voice"] or fp.VOICES.get(lang, fp.VOICES["en"])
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
                 tags=[], destination_id=did, autoqueue=True, meta_edited=True, short_cover=False, reframe=False,
                 frame_title=False, cta_on=False, credit_on=False, status="draft", error=None, publish_at=placed["slot"],
                 thumb_text=(topic["dish"] or topic["topic"]).upper()[:60],
                 kw={"basis": "film", "film": {"v": 1, "format": fmt, "topic": topic["topic"], "dish": topic["dish"],
                                              "why": topic["why"], "lang": lang, "voice": voice, "structure": structure,
                                              "last_structure": last, "target": _iso(target), "by": by, "at": _iso(now),
                                              "state": "wanted", "tries": 0, "moved": placed.get("moved"),
                                              "frames": _frames_for(s, did, topic["dish"])}})
        s.add(c)
        s.commit()
        cid = c.id
        _remember_topic(topic["topic"], topic["dish"], cid, now)
        _note(last_structure=structure, skipped=None, planned={"cid": cid, "topic": topic["topic"], "format": fmt,
                                                               "publish": _iso(placed["slot"])})
    try:
        from . import acl

        acl.record_here(PERM, f"Film planned: {topic['topic'][:100]} (#{cid}, {fmt})")
    except Exception:  # noqa: BLE001
        pass
    return {"cid": cid, "topic": topic["topic"], "format": fmt, "publish_at": _iso(placed["slot"]), "moved": placed.get("moved"),
            "structure": structure}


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
            if f.get("state") in WAITING and c.status == "draft" and c.publish_at and c.publish_at - now < GIVE_UP:
                c.status, c.autoqueue, c.publish_at = "failed", False, None
                c.error = "Film not made in time (is the helper PC on and ready for films?). Its day went back to the Shorts."
                c.kw = {**c.kw, "film": {**f, "state": "failed"}}
                out["gave_up"] += 1
        s.commit()
    if not cfg["on"]:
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
            if c.kw["film"].get("state") in WAITING and c.status == "draft" and c.youtube_id is None:
                c.status, c.error, c.autoqueue, c.publish_at = "failed", why, False, None
                c.kw = {**c.kw, "film": {**c.kw["film"], "state": "cancelled"}}
                n += 1
        s.commit()
    return n


# ---------------------------------------------------------------- the helper PC
def note_helper(v: str | None):
    """What the helper said about films on its poll ("1" or "0:<why>"); written at most every 10 minutes."""
    if v is None:
        return
    v = v[:200]
    st = _state().get("helper") or {}
    at = _dt(st.get("at"))
    if st.get("v") == v and at and utcnow() - at < timedelta(minutes=10):
        return
    _note(helper={"v": v, "at": _iso(utcnow())})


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
    """At most one film job, to a helper that says it can make films; never while another film is being made."""
    note_helper(film_header)
    if film_header and film_header.startswith("busy:"):  # still making one: keep its lease, offer nothing else
        try:
            busy = int(film_header[5:])
        except ValueError:
            return []
        with SessionLocal() as s:
            c = s.get(Clip, busy)
            if c is not None and is_film(c) and c.kw["film"].get("state") == "making" and c.kw["film"].get("worker") == wid:
                c.kw = {**c.kw, "film": {**c.kw["film"], "lease": _iso(now)}}
                s.commit()
        return []
    if film_header != "1" or not allowed():
        return []
    with SessionLocal() as s:
        rows = [c for c in films(s) if c.status == "draft" and c.kw["film"].get("state") in WAITING]
        for c in rows:
            f = c.kw["film"]
            lease = _dt(f.get("lease"))
            if f.get("state") == "making" and lease and now - lease < LEASE:
                return []  # one film at a time
        rows.sort(key=lambda c: (c.publish_at or now, c.id))
        for c in rows:
            f = dict(c.kw["film"])
            if int(f.get("tries") or 0) >= MAX_TRIES:
                c.status, c.autoqueue, c.publish_at = "failed", False, None
                c.error = f"The helper PC could not make this film ({MAX_TRIES} tries): " + (f.get("error") or "unknown error")
                c.kw = {**c.kw, "film": {**f, "state": "failed"}}
                continue
            f.update(state="making", lease=_iso(now), tries=int(f.get("tries") or 0) + 1, worker=wid)
            c.kw = {**c.kw, "film": f}
            s.commit()
            frames = [{"url": f"/api/worker/film-frame/{c.id}/{i}", **{k: x[k] for k in ("what", "credit", "license", "source")}}
                      for i, x in enumerate(f.get("frames") or [])]
            return [{"type": "film", "clip_id": c.id, "topic": f["topic"], "dish": f.get("dish"), "format": f["format"],
                     "lang": f["lang"], "voice": f["voice"], "structure": f.get("structure"),
                     "last_structure": f.get("last_structure"), "frames": frames}]
        s.commit()
    return []


def failed(cid: int, error: str) -> dict:
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is None or not is_film(c):
            return {"ok": False}
        f = dict(c.kw["film"])
        if f.get("state") != "making":
            return {"ok": True, "ignored": True}
        f.update(state="wanted", lease=None, error=(error or "")[:300])
        if int(f.get("tries") or 0) >= MAX_TRIES:
            f["state"] = "failed"
            c.status, c.autoqueue, c.publish_at = "failed", False, None
            c.error = f"The helper PC could not make this film ({MAX_TRIES} tries): {(error or '')[:300]}"
        c.kw = {**c.kw, "film": f}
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
TITLE_TAILS = {"en": [" 🤯", " 🍛", " 😱", " 👀", " 🔥"], "hinglish": [" 🤯", " 😋", " 😱", " 👀", " 🔥"]}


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


def check_photos(photos) -> list[dict]:
    """Every picture must have a free licence (or be a frame of the channel's own licensed clip, with its credit)."""
    if not isinstance(photos, list) or not photos:
        raise Refused("no photo credits were sent")
    out = []
    for p in photos[:60]:
        if not isinstance(p, dict):
            raise Refused("a photo record is broken")
        lic, credit = str(p.get("license") or ""), str(p.get("credit") or "")
        own = bool(p.get("own_clip"))
        if own:
            if not credit:
                raise Refused("a clip frame without its credit")
        elif not re.search(r"public domain|^pd\b|^pd-|cc0|cc[- ]by(?!.*\bnc\b)(?!.*\bnd\b)", lic, re.I):
            raise Refused(f"photo {p.get('id')} has a licence that is not free ({lic or 'none'})")
        out.append({k: str(p.get(k) or "")[:300] for k in ("id", "what", "credit", "license", "license_url", "source")}
                   | {"own_clip": own})
    return out


def deliver(cid: int, file, meta_raw: str) -> dict:
    from .ingest import stream_seconds

    try:
        meta = json.loads(meta_raw or "{}")
    except ValueError:
        raise Refused("the film's details are not readable")
    photos = check_photos(meta.get("photos"))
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
        f.update(state="made", lease=None, made_at=_iso(utcnow()), photos=photos, script=script,
                 timing=meta.get("timing") if isinstance(meta.get("timing"), dict) else None,
                 structure=script.get("structure") or f.get("structure"), story=str(meta.get("story") or script.get("story") or "")[:500],
                 render_s=meta.get("render_s"), total_s=meta.get("total_s"), review=meta.get("review"), seconds=round(secs, 2),
                 source=script.get("source"), size=meta.get("size"))
        c.kw = {**c.kw, "film": f}
        c.end, c.title, c.description, c.tags, c.thumb_text = round(secs, 2), title, desc, tags, hook_text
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

    executor.submit(run_render, cid)  # by its usual name (the watchdog sees it); render.run_render comes to run() here
    return {"ok": True, "seconds": round(secs, 2)}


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
                if f.get("state") not in WAITING:
                    f.update(state="wanted", tries=0, lease=None)
                c.kw = {**c.kw, "film": f}
                c.status, c.error, c.autoqueue = "draft", None, True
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
            if not c.thumb_custom:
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
            final, error = ("queued" if (c.autoqueue and c.title and c.description and c.publish_at) else "rendered"), None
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
                                 "story": bool(f.get("script"))})
    return out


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

    class NowIn(BaseModel):
        format: str = "short"

    class FailIn(BaseModel):
        error: str = ""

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

    @r.get("/api/films/{cid}/story")
    def films_story(cid: int, prompts: int = Query(0)):
        try:
            return story(cid, bool(prompts))
        except LookupError as e:
            raise HTTPException(404, str(e))

    @r.post("/api/worker/film/{cid}")
    def worker_film(cid: int, request: Request, file: UploadFile = File(...), meta: str = Form("{}")):
        _helper(request)
        try:
            return deliver(cid, file.file, meta)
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
