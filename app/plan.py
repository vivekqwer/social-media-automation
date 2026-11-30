"""Plan to a horizon (30 Nov 2026: the owner wants 5 viral food Shorts a day planned to 31 Dec 2027, made day by day,
visible on the dashboard, with no manual steps).

Nothing here makes or schedules clips: the rolling line already exists (autopilot: the sources, queue_cap, the disk
check; the PC archive). A year is never rendered ahead. This module is

* a FORECAST (status / GET /api/plan, the home page card "Plan to <horizon>"): per channel the posts a day, the
  clips still needed to the horizon, what waits now and how many days that covers, the supply (clips that went into
  the line per day over the last 7 and 14 days), what was turned away and why, and in plain words whether the line
  stays full or on which day it runs short at this rate. A number that cannot be derived reliably is None, with the
  reason in "notes";
* a POPULARITY FLOOR for source videos (switch "sources.popular"): a video is only cut when it has enough views OR
  enough views a day (either one). The numbers come with the video details the app reads anyway (videos.list costs one
  unit whatever parts are asked: "statistics" was added to that same call; yt-dlp returns them too) — no extra YouTube
  quota. Unknown numbers never refuse a video. A refused video that could pass a LOWER level is remembered with its
  numbers (never fetched again while it is still below the floor; a topic search pages past it) and comes back by
  itself when the floor is lower; one below even the lowest level stays marked as seen by its source for good. Nothing
  is ever forgotten and read again. What the floor may spend is bounded: a source's run stops after
  MAX_REFUSALS_PER_RUN refusals, after a refusal the next video is only read while the day's uploads are covered
  (quota.can_read), and FLOOR_READS_PER_DAY refused reads a day per account is the hard ceiling (then the sources
  wait until tomorrow). The floor RELAXES one step a day while less than the day's need went into the line and the
  floor refused something; it tightens one step again after 7 full days;
* SELF-CORRECTION (switch "plan.autofix", the account's own on/off): when a channel's supply was below its daily need
  on each of the last 3 full days — and the line is not simply full to its cap, and the disk is not low — at most
  MAX_NEW_PER_DAY new sources a day are switched on for the channel's own niche: creators whose Creative Commons
  videos already gave good on-topic clips on this channel (a channel source, CC only), then phrases of the channel's
  niche that still wait (a topic source, CC only). Every video of a new source still goes through the same gates
  (strike list, licence, niche guard, blocked words, popularity floor) and every clip through the quality check.
  Each addition is logged, counted against the account's own source limit and switches, and undoable (switched off,
  never deleted; never added again). When nothing safe can be done, the card says exactly what is short.

Everything is per account (tenant): its own settings ("plan", "plan_state", "pop_floor"), its own sources and clips.
"""
import json
import logging
from collections import Counter
from datetime import date, datetime, timedelta

from .db import Channel, Clip, Destination, Project, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)

PERM_VIEW, PERM_FIX, PERM_FLOOR = "plan.view", "plan.autofix", "sources.popular"
KEY, STATE, FLOOR = "plan", "plan_state", "pop_floor"
IST = -330
SHORT_DAYS = 3  # full days in a row below the daily need before anything is added
MAX_NEW_PER_DAY = 2  # new sources a day (per account)
MAX_ADDED_ON = 20  # sources added by the plan and still switched on, at most
PROVEN_MIN = 2  # source videos of one creator that already gave good clips on this channel
CAP_NEAR = 0.9  # the line counts as "full to its cap" from this share on (the sources pause at the cap)
KEEP_DAYS = 45  # days of counters kept
HELD_MAX = 1500  # refused videos remembered (ids + numbers) so that they come back when the floor is lower
MAX_REFUSALS_PER_RUN = 5  # a source's run stops after this many videos below the floor (each cost one video read)
FLOOR_READS_PER_DAY = 100  # video reads a day, per account, that may end in "not popular enough": what the floor may
#                            spend at most (YouTube quota units; about 1,350 are spare beyond the day's 5 uploads)
STATUS_TTL = 180.0  # seconds the card's numbers are remembered per account (the page asks often)
LOG_KEEP = 60

# (views, views a day): a video passes with EITHER one. LEVELS[0] is the floor a copy starts with.
# 50,000 views is what the app already calls popular for a creator's video (creator_discovery.MIN_VIEWS); 1,500 a day
# lets a new video that is taking off pass before it has 50,000. Each step down is about half; below 2,000 views (or
# 60 a day) a video has shown no pull at all, so the floor never goes lower than that.
LEVELS = [(50_000, 1_500), (20_000, 600), (10_000, 300), (5_000, 150), (2_000, 60)]
TIGHTEN_AFTER = 7  # full days with enough supply before the floor goes one step up again

REASONS = {"quality_repeat": "repeats a moment already made (quality check)", "quality": "failed the quality check",
           "off_topic": "off topic for the channel", "blocked_word": "about a blocked word",
           "not_popular": "not popular enough yet", "not_cc": "not Creative Commons"}
VIDEO_REASONS = ("off_topic", "blocked_word", "not_popular", "not_cc")  # counted when a VIDEO is skipped (plan_state)


def on(key: str) -> bool:
    """The Super Admin's switch for the account (and, for the owner's own copy, its own off list)."""
    try:
        from . import hooks

        return hooks.on(key)
    except Exception:  # noqa: BLE001
        return True


# ---------------------------------------------------------------- settings and state
def _load(key: str) -> dict:
    try:
        v = json.loads(get_setting(key) or "{}")
    except (TypeError, ValueError):
        v = {}
    return v if isinstance(v, dict) else {}


def default_horizon(today: date | None = None) -> date:
    """31 December of next year."""
    today = today or utcnow().date()
    return date(today.year + 1, 12, 31)


def settings() -> dict:
    v = _load(KEY)
    try:
        h = date.fromisoformat(str(v.get("horizon"))) if v.get("horizon") else None
    except ValueError:
        h = None
    return {"horizon": h or default_horizon(), "horizon_own": h is not None, "auto": v.get("auto") is not False}


def save(horizon: str | None = None, auto: bool | None = None) -> dict:
    v = _load(KEY)
    if horizon is not None:
        if horizon == "":
            v.pop("horizon", None)
        else:
            h = date.fromisoformat(horizon)  # ValueError -> 400 in the route
            if h <= utcnow().date() or h > utcnow().date() + timedelta(days=3660):
                raise ValueError("The plan's last day must be in the future (at most 10 years ahead).")
            v["horizon"] = h.isoformat()
    if auto is not None:
        v["auto"] = bool(auto)
    set_setting(KEY, json.dumps(v))
    return settings()


def _state() -> dict:
    st = _load(STATE)
    st.setdefault("turned", {})  # {YYYY-MM-DD: {reason: n}} videos skipped before they became clips
    st.setdefault("added", [])  # sources switched on by the plan: {id, kind, query, name, dest, at, why}
    st.setdefault("undone", [])  # "kind|query" never added again
    st.setdefault("log", [])
    return st


def _save_state(st: dict):
    keep = (utcnow().date() - timedelta(days=KEEP_DAYS)).isoformat()
    st["turned"] = {d: v for d, v in (st.get("turned") or {}).items() if d >= keep}
    st["log"] = (st.get("log") or [])[-LOG_KEEP:]
    set_setting(STATE, json.dumps(st))


def _note(st: dict, text: str):
    st.setdefault("log", []).append({"at": utcnow().isoformat() + "Z", "text": text[:400]})
    try:
        from . import acl

        acl.record_here("plan.autofix", text[:480])
    except Exception:  # noqa: BLE001
        pass
    log.info("plan: %s", text)


def count(reason: str, n: int = 1):
    """autopilot: a video was skipped before it became a clip (never raises)."""
    try:
        st = _state()
        st.setdefault("since", utcnow().date().isoformat())
        day = st["turned"].setdefault(utcnow().date().isoformat(), {})
        day[reason] = int(day.get(reason) or 0) + n
        _save_state(st)
    except Exception:  # noqa: BLE001
        log.exception("plan: counting a skipped video")


# ---------------------------------------------------------------- the popularity floor
def per_day_views(views, published, now: datetime | None = None) -> float | None:
    """Views a day since the video went up (None = unknown)."""
    if views is None or not published:
        return None
    try:
        t = datetime.fromisoformat(str(published).replace("Z", "").split("+")[0])
    except ValueError:
        try:
            t = datetime.strptime(str(published)[:8], "%Y%m%d")  # yt-dlp's upload_date
        except ValueError:
            return None
    days = max(1.0, ((now or utcnow()) - t).total_seconds() / 86400)
    return float(views) / days


def passes(views, per_day, level: int) -> bool:
    """Does a video pass the floor of this level? Enough views OR enough views a day; unknown views never refuse."""
    if views is None:
        return True
    v, r = LEVELS[max(0, min(int(level), len(LEVELS) - 1))]
    return float(views) >= v or (per_day is not None and float(per_day) >= r)


def floor() -> dict:
    """The floor in force for this account: {"on", "level", "views", "per_day", "levels", "manual", "at", "why"}."""
    v = _load(FLOOR)
    try:
        level = max(0, min(int(v.get("level") or 0), len(LEVELS) - 1))
    except (TypeError, ValueError):
        level = 0
    is_on = on(PERM_FLOOR) and v.get("on") is not False
    return {"on": is_on, "level": level, "views": LEVELS[level][0], "per_day": LEVELS[level][1],
            "levels": [list(x) for x in LEVELS], "manual": bool(v.get("manual")), "at": v.get("at"), "why": v.get("why") or "",
            "switch": on(PERM_FLOOR)}


def set_floor(on_: bool | None = None, level: int | None = None, manual: bool | None = None, why: str = "") -> dict:
    v = _load(FLOOR)
    if on_ is not None:
        v["on"] = bool(on_)
    if level is not None:
        v["level"] = max(0, min(int(level), len(LEVELS) - 1))
        v["at"], v["why"] = utcnow().isoformat() + "Z", why[:200]
    if manual is not None:
        v["manual"] = bool(manual)  # set by hand (Super Admin): the daily step leaves the level alone
    set_setting(FLOOR, json.dumps(v))
    return floor()


def _held() -> dict:
    v = _load(FLOOR).get("held")
    return v if isinstance(v, dict) else {}


def held_back(video_id: str, fl: dict | None = None, held: dict | None = None) -> bool:
    """A video the floor refused before and that is still below the floor in force (decided from the numbers
    remembered then: it is not fetched again). False once the floor is low enough — then it is tried again."""
    fl = fl or floor()
    if not fl["on"]:
        return False
    row = (held if held is not None else _held()).get(str(video_id))
    if not row:
        return False
    return not passes(row[0], row[1], fl["level"])


def is_held(video_id: str) -> bool:
    """Is this refused video remembered (it may come back at a lower floor)? False = it was below even the lowest
    level, or the memory was full: its source keeps it marked as seen, so it is never read again."""
    return str(video_id) in _held()


def held_ids() -> set:
    """Ids still held back by the floor in force: a topic search skips them and pages on (one settings read)."""
    fl = floor()
    if not fl["on"]:
        return set()
    held = _held()
    return {v for v in held if held_back(v, fl, held)}


def not_held(ids: list) -> list:
    """autopilot: the candidates without the videos still held back by the floor (one settings read)."""
    fl = floor()
    if not fl["on"] or not ids:
        return list(ids or [])
    held = _held()
    return [i for i in ids if not held_back(i, fl, held)]


def spent_today(now: datetime | None = None) -> int:
    """Video reads that ended in "not popular enough" today (UTC day), for this account."""
    sp = _load(FLOOR).get("spent")
    day = (now or utcnow()).date().isoformat()
    return int(sp.get("n") or 0) if isinstance(sp, dict) and sp.get("d") == day else 0


def reads_left(now: datetime | None = None) -> int | None:
    """Refused reads the floor may still cause today (None = the floor is off: nothing is counted)."""
    return max(0, FLOOR_READS_PER_DAY - spent_today(now)) if floor()["on"] else None


def read_block(after_refusal: bool = False) -> str:
    """autopilot, before a source reads the next video: '' = go on. The day's ceiling is used up -> the sources wait
    until tomorrow. Right after a refusal (the extra read only the floor causes) also: uploads first — the next
    video is only read while today's YouTube budget still covers every upload that is due."""
    left = reads_left()
    if left is None:
        return ""
    if left <= 0:
        return (f"paused: {FLOOR_READS_PER_DAY} videos were checked today and were not popular enough; the sources "
                "go on tomorrow (the popularity floor lowers itself when too few pass)")
    if after_refusal:
        try:
            from . import quota
            from .comments import _uploads_due_here

            if not quota.can_read(1, _uploads_due_here()):
                return "paused: today's YouTube budget is kept for the uploads (no more videos are checked for popularity)"
        except Exception:  # noqa: BLE001
            pass
    return ""


def floor_check(info: dict, mode: str | None = None, kind: str | None = None) -> str:
    """autopilot._process_video: '' = the video may be cut. Else the plain reason. My own videos, viral picks (chosen
    for their numbers already) and videos whose views are unknown always pass. A refusal counts toward the day's
    ceiling; the video is remembered with its numbers when a lower level could let it pass (is_held) — nothing is
    ever dropped from that memory, so nothing is read twice; when it is full the video simply stays seen."""
    if mode in ("own", "original") or kind in ("viral", "reel"):
        return ""
    fl = floor()
    if not fl["on"]:
        return ""
    vid = str(info.get("video_id"))
    views = info.get("src_views")
    rate = per_day_views(views, info.get("src_published"))
    if passes(views, rate, fl["level"]):
        return ""
    try:
        v = _load(FLOOR)
        held = v.get("held") if isinstance(v.get("held"), dict) else {}
        if passes(views, rate, len(LEVELS) - 1) and (vid in held or len(held) < HELD_MAX):
            held[vid] = [int(views), round(rate, 1) if rate is not None else None, utcnow().date().isoformat()]
        v["held"] = held
        day = utcnow().date().isoformat()
        sp = v.get("spent") if isinstance(v.get("spent"), dict) and v["spent"].get("d") == day else {"d": day, "n": 0}
        sp["n"] = int(sp.get("n") or 0) + 1
        v["spent"] = sp
        set_setting(FLOOR, json.dumps(v))
    except Exception:  # noqa: BLE001
        log.exception("plan: remembering a video below the floor")
    return (f"not popular enough yet ({int(views):,} views" + (f", {rate:,.0f} a day" if rate is not None else "")
            + f"; the floor is {fl['views']:,} views or {fl['per_day']:,} a day)")


def floor_step(daily: list, need: int, refused: list, fl: dict | None = None) -> tuple[int, str]:
    """Pure. The floor's next level and why. daily = clips that went into the line on each of the last full days
    (oldest first), refused = videos the floor refused on those days, need = clips a day the account needs.
    One step down when yesterday brought less than the need AND the floor refused something in the last 3 days (else
    a lower floor would change nothing); one step up after TIGHTEN_AFTER full days that all met the need."""
    fl = fl or floor()
    level = int(fl["level"])
    if not daily or need <= 0:
        return level, ""
    if daily[-1] < need and sum(refused[-3:]) > 0 and level < len(LEVELS) - 1:
        v, r = LEVELS[level + 1]
        return level + 1, (f"only {daily[-1]} of {need} clips went into the line yesterday and the floor turned "
                           f"{sum(refused[-3:])} video(s) away: lowered to {v:,} views or {r:,} a day")
    if level > 0 and len(daily) >= TIGHTEN_AFTER and all(x >= need for x in daily[-TIGHTEN_AFTER:]):
        v, r = LEVELS[level - 1]
        return level - 1, f"{TIGHTEN_AFTER} days in a row met the need: raised again to {v:,} views or {r:,} a day"
    return level, ""


# ---------------------------------------------------------------- the forecast (pure)
def clips_needed(per_day: int, ahead: int, today: date, horizon: date) -> int:
    """Clips still to make so that every day from tomorrow to the horizon has its posts."""
    return max(0, int(per_day) * max(0, (horizon - today).days) - int(ahead))


def forecast(ahead: int, per_day: int, supply: float | None, today: date, horizon: date, capped: bool = False) -> dict:
    """Pure. ahead = videos that already hold a future publish time, per_day = posts a day, supply = clips a day that
    went into the line lately (None = unknown), capped = the line is full to its cap (the sources pause there, so a
    low supply says nothing). {"state": "done" | "full" | "short" | "unknown", "date", "runway_days", "text"}."""
    days = max(0, (horizon - today).days)
    if not per_day or per_day <= 0:
        return {"state": "unknown", "date": None, "runway_days": None, "text": "The posts a day of this channel are not set."}
    runway = ahead / per_day
    out = {"runway_days": round(runway, 1), "date": None}
    if ahead >= per_day * days:
        return {**out, "state": "done", "text": f"Every day to {horizon:%d %b %Y} already has its videos."}
    if capped:
        return {**out, "state": "full", "text": (f"Stays full: the line is at its limit ({ahead} videos, about {runway:.0f} days). "
                                                  "New clips are made as videos go out.")}
    if supply is None:
        return {**out, "state": "unknown", "text": "Not enough days of numbers yet to say whether the line stays full."}
    if supply >= per_day:
        return {**out, "state": "full", "text": f"Stays full: about {supply:.1f} new clips a day come in, {per_day} go out."}
    empty_in = ahead / (per_day - supply)  # the line shrinks by (per_day - supply) a day
    if empty_in >= days:
        return {**out, "state": "full", "text": (f"Reaches {horizon:%d %b %Y}: about {supply:.1f} new clips a day come in, "
                                                  f"{per_day} go out, and what waits covers the difference.")}
    d = today + timedelta(days=int(empty_in))
    return {**out, "state": "short", "date": d.isoformat(),
            "text": (f"Runs short on {d:%d %b %Y} at this rate: about {supply:.1f} new clips a day come in, {per_day} go out "
                     f"({per_day - supply:.1f} a day missing).")}


# ---------------------------------------------------------------- numbers from the tables
# a clip that was made and went into the line (and maybe on to YouTube) — or waits for the owner's approval
# ("rendered": an account with "Review first" makes clips too; not counting them made such accounts look short)
LINE = ("queued", "uploading", "uploaded", "rendered")
MAKING = ("fetching", "rendering")


def _tz() -> int:
    try:
        from .tuneups import _posts

        v = _posts().get("tz_offset")
        return int(v) if v is not None else IST
    except Exception:  # noqa: BLE001
        return IST


def _lday(t: datetime, tz: int) -> date:
    return (t - timedelta(minutes=tz)).date()


def posts_per_day(s, dest_id: int) -> int | None:
    """Posts a day of this channel: the copy's posts-per-day setting, else the upload times of its active sources."""
    try:
        from .tuneups import _posts

        n = _posts().get("n")
        if n:
            return int(n)
    except Exception:  # noqa: BLE001
        pass
    counts = [len([x for x in str(c.post_times).split(",") if x.strip()])
              for c in s.query(Channel).filter(Channel.destination_id == dest_id, Channel.auto.is_(True),
                                               Channel.post_times.isnot(None), Channel.post_times != "",
                                               (Channel.kind.is_(None)) | (Channel.kind != "viral"))]
    return max(counts) if counts else None


FILM_MODE = "film"  # app/films.py: a story film's project; it takes one Short's place on its day


def films_per_day(s, dest_id: int) -> int:
    """Story Shorts a day this channel gets from app/films.py (0-2): each takes one Short's place, so the line of clips
    needs that many fewer a day. 0 when films are off, switched off for the account, made for another channel, or no
    helper PC can make them right now (films.helper_ready: then films.films_due plans none)."""
    try:
        from . import films

        if not films.allowed():
            return 0
        cfg = films.settings()
        if not cfg.get("on") or films.dest_for(s, cfg) != dest_id or not films.helper_ready()[0]:
            return 0  # (no helper PC that can make films: none are planned, the clips keep every place)
        return int(films.per_day_now(cfg)[0] or 0)
    except Exception:  # noqa: BLE001  (a forecast never fails for this)
        return 0


def supply_days(s, dest_id: int, now: datetime, tz: int, days: int = 14) -> list:
    """Clips of this channel that went into the line, per local day, for the last `days` FULL days (oldest first).
    Counted by the day the clip was made (Clip.created_at): a parked clip brought back later counts on its first day.
    Story films are not clips of the line (films_per_day counts their places)."""
    today = _lday(now, tz)
    start = datetime.combine(today - timedelta(days=days), datetime.min.time()) + timedelta(minutes=tz)
    rows = s.query(Clip.created_at, Clip.status).join(Project, Project.id == Clip.project_id).filter(
        Clip.destination_id == dest_id, Clip.created_at >= start, Clip.removed_at.is_(None),
        (Project.mode.is_(None)) | (Project.mode != FILM_MODE)).all()
    per = Counter()
    for at, status in rows:
        if status in LINE or status in MAKING:  # (being made right now: it goes into the line or to review next)
            per[_lday(at, tz)] += 1
    return [per.get(today - timedelta(days=i), 0) for i in range(days, 0, -1)]


def turned_away(s, dest_id: int | None, now: datetime, days: int = 14) -> dict:
    """What was turned away in the last `days` days, by reason. Clips from the table (rejected / parked drafts made in
    that time); skipped VIDEOS from the day counters (whole account: a skipped video has no row)."""
    since = now - timedelta(days=days)
    out = {k: 0 for k in REASONS}
    q = s.query(Clip.error).filter(Clip.status == "draft", Clip.created_at >= since, Clip.error.isnot(None))
    if dest_id is not None:
        q = q.filter(Clip.destination_id == dest_id)
    for (err,) in q:
        e = err or ""
        if e.startswith("Quality check:"):
            out["quality_repeat" if "repeats the moment" in e else "quality"] += 1
        elif e.startswith("Parked: off topic"):
            out["blocked_word" if "blocked word" in e else "off_topic"] += 1
    return out


def turned_videos(now: datetime, days: int = 14) -> tuple[dict, str | None]:
    """({reason: videos skipped}, counted since) for the whole account."""
    st = _state()
    lo = (now.date() - timedelta(days=days)).isoformat()
    out = {k: 0 for k in VIDEO_REASONS}
    for d, v in st["turned"].items():
        if d >= lo:
            for k in VIDEO_REASONS:
                out[k] += int((v or {}).get(k) or 0)
    return out, st.get("since")


def _helper() -> bool | None:
    try:
        from . import workers
        from .db import Worker

        with SessionLocal() as s:
            rows = s.query(Worker).filter(Worker.approved.is_(True), Worker.last_seen >= utcnow() - timedelta(minutes=30)).all()
        return bool(rows) or bool(workers.central_online("source", timedelta(minutes=30)))
    except Exception:  # noqa: BLE001
        return None


def status(now: datetime | None = None) -> dict:
    """Everything the card shows. Read-only."""
    from . import autopilot

    now = now or utcnow()
    tz = _tz()
    cfg, fl = settings(), floor()
    today = _lday(now, tz)
    cap = autopilot.queue_cap()
    free = autopilot.disk_free_gb()
    st = _state()
    vids, since = turned_videos(now)
    notes = []
    if not since or since > (today - timedelta(days=14)).isoformat():
        notes.append("Skipped videos (off topic, blocked word, not popular enough, not Creative Commons) are counted "
                     + (f"since {since}" if since else "from the first skipped video on") + "; earlier ones were not recorded.")
    notes.append("Supply counts a clip on the day it was first made (the table has no “went into the line” time).")
    chans = []
    with SessionLocal() as s:
        for d in s.query(Destination).order_by(Destination.id):
            posts = posts_per_day(s, d.id)
            fpd = films_per_day(s, d.id) if posts else 0
            per_day = max(0, posts - fpd) if posts else posts  # the clips' share of the posts: each story film takes one place
            ahead = s.query(Clip).join(Project, Project.id == Clip.project_id).filter(
                Clip.destination_id == d.id, Clip.status.in_(autopilot.HOLDS_SLOT), Clip.publish_at.isnot(None),
                Clip.publish_at > now, Clip.removed_at.is_(None), Clip.kept_private.isnot(True),
                (Project.mode.is_(None)) | (Project.mode != FILM_MODE)).count()
            queued = s.query(Clip).filter(Clip.destination_id == d.id, Clip.status == "queued", Clip.youtube_id.is_(None)).count()
            backlog = s.query(Clip).filter(Clip.destination_id == d.id, Clip.status.in_(["queued", "fetching", "rendering"])).count()
            last = s.query(Clip.publish_at).filter(Clip.destination_id == d.id, Clip.status.in_(autopilot.HOLDS_SLOT),
                                                   Clip.publish_at > now, Clip.removed_at.is_(None)).order_by(Clip.publish_at.desc()).first()
            first_clip = s.query(Clip.created_at).filter(Clip.destination_id == d.id).order_by(Clip.created_at).first()
            daily = supply_days(s, d.id, now, tz, 14)
            age = (now - first_clip[0]).days if first_clip and first_clip[0] else 0
            s7 = round(sum(daily[-7:]) / 7, 2) if age >= 7 else None
            s14 = round(sum(daily) / 14, 2) if age >= 14 else None
            if s7 is None:
                notes.append(f"{d.name or 'Channel'}: clips are made for less than 7 days, so the supply a day is not known yet.")
            capped = backlog >= cap * CAP_NEAR
            fc = forecast(ahead, per_day or 0, s7, today, cfg["horizon"], capped)
            away = turned_away(s, d.id, now)
            sources_on = s.query(Channel).filter(Channel.destination_id == d.id, Channel.auto.is_(True),
                                                 (Channel.kind.is_(None)) | (Channel.kind != "viral")).count()
            short3 = bool(per_day) and age >= SHORT_DAYS and all(x < per_day for x in daily[-SHORT_DAYS:])
            chans.append({
                "dest_id": d.id, "channel": d.name, "posts_per_day": posts, "films_per_day": fpd, "clips_per_day": per_day,
                "needed": clips_needed(per_day, ahead, today, cfg["horizon"]) if per_day else None,
                "ahead": ahead, "queued": queued, "backlog": backlog, "capped": capped,
                "last_day": _lday(last[0], tz).isoformat() if last else None,
                "runway_days": fc["runway_days"], "supply_7": s7, "supply_14": s14, "daily": daily,
                "turned_away": away, "forecast": fc, "sources_on": sources_on, "short_3_days": short3,
                "paused": bool(d.paused)})
    for c in chans:
        c["doing"] = _doing(c, cfg, fl, free, st)
    return {"on": on(PERM_VIEW), "horizon": cfg["horizon"].isoformat(), "horizon_default": not cfg["horizon_own"],
            "today": today.isoformat(), "channels": chans, "turned_videos": vids, "turned_since": since,
            "reasons": REASONS, "floor": {k: fl[k] for k in ("on", "level", "views", "per_day", "manual", "why", "at")},
            "floor_levels": fl["levels"],
            "disk_free_gb": round(free, 2) if free is not None else None, "disk_min_gb": autopilot.min_free_gb(),
            "floor_reads": {"today": spent_today(now), "max": FLOOR_READS_PER_DAY},
            "queue_cap": cap, "helper_online": _helper(), "auto": cfg["auto"], "autofix": on(PERM_FIX),
            "added": [a for a in st["added"] if not a.get("off")][-10:], "log": st["log"][-8:], "notes": notes}


_cache: dict = {}  # account (tenant id) -> (time, answer); keyed by account, never one value for all


def status_cached(fresh: bool = False) -> dict:
    """status() for the page: computed at most every STATUS_TTL seconds per account (an open dashboard asks again and
    again; the numbers move by the hour). fresh=True after the account changed something on the card."""
    import time

    from . import tenant

    tid = tenant.current()
    hit_ = _cache.get(tid)
    if not fresh and hit_ and time.time() - hit_[0] < STATUS_TTL:
        return hit_[1]
    out = status()
    _cache[tid] = (time.time(), out)
    return out


def _doing(c: dict, cfg: dict, fl: dict, free, st: dict) -> list:
    """Plain sentences: what the system does about a shortfall, or exactly what is short."""
    out = []
    fc = c["forecast"]
    if fc["state"] in ("done", "full") and not c["short_3_days"]:
        return out
    if c["paused"]:
        out.append("Uploads to this channel are paused: press Resume on the dashboard.")
    if c["capped"]:
        out.append("Nothing needs doing: the line is at its limit, the sources wait until videos go out.")
        return out
    from . import autopilot

    if free is not None and free < autopilot.min_free_gb():
        out.append(f"The server's disk is nearly full ({free:.1f} GB free): new clips wait until uploads free space. "
                   "Nothing else is short.")
        return out
    if not c["sources_on"]:
        out.append("No source is switched on for this channel: pick the channel's topic in Sources.")
    if c["short_3_days"]:
        if not on(PERM_FIX):
            out.append("Fewer clips than needed for 3 days. Adding sources by itself is switched off for this account.")
        elif not cfg["auto"]:
            out.append("Fewer clips than needed for 3 days. “Fix it by itself” is switched off here: switch it on, or add sources.")
        else:
            last = next((x for x in reversed(st.get("log") or []) if f"#{c['dest_id']}:" in x.get("text", "")), None)
            out.append("Fewer clips than needed for 3 days: " + (last["text"].split(":", 1)[1].strip() if last else
                                                                 "up to 2 new sources of the channel's own topic are switched on a day."))
    ta = c["turned_away"]
    if ta["quality_repeat"] >= 5:
        out.append(f"{ta['quality_repeat']} clips were stopped because they repeat a moment already made: the sources "
                   "bring the same videos again — more different source videos are needed, not more clips of the same ones.")
    if fl["on"] and fl["level"] > 0:
        out.append(f"The popularity floor was lowered to {fl['views']:,} views or {fl['per_day']:,} a day so that enough videos pass.")
    return out


# ---------------------------------------------------------------- self-correction
def _source_key(kind: str, query: str) -> str:
    return f"{kind}|{(query or '').strip().lower()}"


def proven_creators(s, dest_id: int, prof: dict, have: set, undone: set) -> list:
    """Creators whose Creative Commons videos already gave on-topic clips on this channel (queued or on YouTube),
    from PROVEN_MIN different videos, not on the never-use list, not a source yet. Most videos first."""
    from . import niche_guard, strikes
    from .ingest import is_cc

    seen: dict = {}
    # (ids first: SELECT DISTINCT over whole projects fails on PostgreSQL, their JSON columns have no equality)
    ids = {pid for (pid,) in s.query(Clip.project_id).filter(
        Clip.destination_id == dest_id, Clip.status.in_(["queued", "uploaded"]), Clip.removed_at.is_(None),
        Clip.kept_private.isnot(True)).distinct()}
    rows = s.query(Project).filter(Project.id.in_(ids), Project.mode == "cc", Project.channel_url.isnot(None)).all() if ids else []
    for p in rows:
        if not p.channel_url or "/channel/UC" not in p.channel_url or not is_cc(p.license):
            continue
        if niche_guard.why_off({**prof, "typical": set()}, p.title, p.tags, p.channel_url, p.mode):
            continue
        seen.setdefault(p.channel_url, {"name": p.channel or "", "n": 0})["n"] += 1
    out = []
    for url, v in seen.items():
        if v["n"] < PROVEN_MIN or strikes.is_blocked(url):
            continue
        key = _source_key("channel", url)
        if key in have or key in undone or any(url.split("/channel/")[-1] in h for h in have):
            continue
        out.append({"kind": "channel", "query": url, "name": v["name"] or url, "n": v["n"],
                    "why": f"{v['n']} of their Creative Commons videos already gave good clips for this channel"})
    return sorted(out, key=lambda x: -x["n"])


def waiting_phrases(s, dest_id: int, have: set, undone: set) -> list:
    """Phrases of the channel's own niche(s) that have no source yet (app/niches.py), as topic sources."""
    from . import niches

    out = []
    keys = [k for (k,) in s.query(Channel.niche).filter(Channel.destination_id == dest_id, Channel.niche.isnot(None),
                                                         Channel.niche != "", Channel.auto.is_(True)).distinct()]
    for k in keys:
        if k not in niches.BY_KEY:
            continue
        for ph in niches.BY_KEY[k]["phrases"]:
            key = _source_key("topic", ph)
            if key in have or key in undone:
                continue
            out.append({"kind": "topic", "query": ph, "name": f"{niches.BY_KEY[k]['label']}: {ph}",
                        "why": f"a phrase of the channel's own topic ({niches.BY_KEY[k]['label']}) that had no source yet"})
    return out


def candidates(s, dest_id: int, undone: set) -> tuple[list, str]:
    """(new sources that are safe to switch on for this channel, '' or why there are none)."""
    from . import niche_guard

    prof = niche_guard.profile(s, dest_id)
    if not prof or prof.get("niche") is False:
        return [], "the channel has no topic yet (Sources → What is your channel about?), so no source is added by itself"
    have = set()
    for c in s.query(Channel).filter((Channel.kind.is_(None)) | (Channel.kind != "viral")):
        have.add(_source_key(c.kind or "channel", c.query))
        if c.resolved_url and c.resolved_url not in ("topic", "trending"):
            have.add(_source_key("channel", c.resolved_url))
    got = proven_creators(s, dest_id, prof, have, undone) + waiting_phrases(s, dest_id, have, undone)
    return got, "" if got else ("no creator with enough good Creative Commons clips on this channel is left to add, and every "
                                "phrase of the channel's topic already has a source — add a source or a creator by hand")


def _added_today(st: dict, today: str) -> int:
    return sum(1 for a in st["added"] if str(a.get("at", ""))[:10] == today)


def _add_source(s, dest_id: int, cand: dict) -> Channel:
    from . import niche_sources

    times, tz = niche_sources._times(s, None)
    from . import acl

    ch = Channel(kind=cand["kind"], query=cand["query"], mode="cc", permission_note="", auto=True, destination_id=dest_id,
                 review_first=not acl.auto_upload(), post_times=times, tz_offset=tz, interval_hours=24,
                 **niche_sources.PER_RUN)
    if cand["kind"] == "topic":
        ch.resolved_url, ch.name = "topic", ("Plan: " + cand["name"])[:300]
    else:
        ch.resolved_url, ch.name, ch.pick = cand["query"], ("Plan: " + cand["name"])[:300], "popular"
    s.add(ch)
    s.flush()
    return ch


def correct(now: datetime | None = None) -> dict:
    """One round of self-correction for this account (see the module text). Bounded: MAX_NEW_PER_DAY a day,
    MAX_ADDED_ON in all, the account's own source limit and switches. Returns {"added": [...], "why": {dest: text}}."""
    from . import acl, autopilot

    now = now or utcnow()
    out = {"added": [], "why": {}}
    if not on(PERM_FIX) or not settings()["auto"]:
        out["off"] = True
        return out
    view = status(now)
    st = _state()
    today = now.date().isoformat()
    undone = set(st["undone"])
    free = autopilot.disk_free_gb()
    for c in view["channels"]:
        did = c["dest_id"]
        if not c["short_3_days"] or c["forecast"]["state"] == "done":
            continue
        why = ""
        if c["capped"]:
            why = "the line is at its limit: nothing to add"
        elif c["paused"]:
            why = "uploads to the channel are paused"
        elif free is not None and free < autopilot.min_free_gb():
            why = f"the server's disk is nearly full ({free:.1f} GB free): more sources would not help"
        elif _added_today(st, today) >= MAX_NEW_PER_DAY:
            why = f"{MAX_NEW_PER_DAY} sources were already added today"
        elif sum(1 for a in st["added"] if not a.get("off")) >= MAX_ADDED_ON:
            why = f"{MAX_ADDED_ON} sources added by the plan are on already: check which of them bring clips"
        if why:
            out["why"][did] = why
            _log_once(st, did, today, why)
            continue
        with SessionLocal() as s:
            cands, none_why = candidates(s, did, undone)
            if not cands:
                out["why"][did] = none_why
                _log_once(st, did, today, none_why)
                continue
            for cand in cands:
                if _added_today(st, today) >= MAX_NEW_PER_DAY or sum(1 for a in st["added"] if not a.get("off")) >= MAX_ADDED_ON:
                    break
                cap = acl.limit("sources")
                if cap is not None and acl.source_count() >= cap:
                    out["why"][did] = f"the account's limit of {cap} sources is reached"
                    _log_once(st, did, today, out["why"][did])
                    break
                block = acl.source_block(cand["kind"])
                if block and "limit" not in block:  # this kind of source is switched off for the account (or all stopped)
                    out["why"][did] = f"{cand['kind']} sources: {block}"
                    continue
                ch = _add_source(s, did, cand)
                s.commit()
                row = {"id": ch.id, "kind": cand["kind"], "query": cand["query"], "name": ch.name, "dest": did,
                       "at": now.isoformat() + "Z", "why": cand["why"]}
                st["added"].append(row)
                out["added"].append(row)
                _note(st, f"#{did}: switched on a new source for {c['channel'] or 'the channel'} — {ch.name} ({cand['why']}). "
                          "Undo it on the Plan card.")
    st["fix_day"] = today
    _save_state(st)
    return out


def _log_once(st: dict, did: int, today: str, why: str):
    text = f"#{did}: nothing was added — {why}"
    if not any(x.get("text") == text and str(x.get("at", ""))[:10] == today for x in st.get("log") or []):
        st.setdefault("log", []).append({"at": utcnow().isoformat() + "Z", "text": text[:400]})


def undo(source_id: int) -> dict:
    """Switch a source the plan added off again (never deleted; its clips stay) and never add it again."""
    st = _state()
    row = next((a for a in st["added"] if int(a.get("id") or 0) == int(source_id) and not a.get("off")), None)
    if row is None:
        raise ValueError("That source was not added by the plan (or is switched off already).")
    with SessionLocal() as s:
        ch = s.get(Channel, int(source_id))
        if ch is not None:
            ch.auto = False
            ch.last_status = "switched off: undone on the Plan card"
            s.commit()
    row["off"] = utcnow().isoformat() + "Z"
    st["undone"] = sorted(set(st["undone"]) | {_source_key(row["kind"], row["query"])})
    _note(st, f"#{row.get('dest')}: undone — {row.get('name')} is switched off again (nothing deleted) and will not be added again.")
    _save_state(st)
    return status()


def floor_due(now: datetime | None = None) -> dict:
    """The floor's daily step for this account (floor_step). Channels whose line is full to its cap, or paused, are
    left out: few new clips there is no shortage, so the floor is not lowered for it. A level set by hand stays."""
    now = now or utcnow()
    fl = floor()
    if not fl["on"] or fl["manual"]:
        return {"level": fl["level"], "changed": False}
    daily, need = [0] * 14, 0
    for c in status(now)["channels"]:
        if c["capped"] or c["paused"] or not c["clips_per_day"]:
            continue
        daily = [a + b for a, b in zip(daily, c["daily"])]
        need += int(c["clips_per_day"])  # (story films take their places: not clips the floor must bring)
    st = _state()
    refused = [int((st["turned"].get((now.date() - timedelta(days=i)).isoformat()) or {}).get("not_popular") or 0)
               for i in range(14, 0, -1)]
    level, why = floor_step(daily, need, refused, fl)
    if level == fl["level"]:
        return {"level": level, "changed": False}
    set_floor(level=level, why=why)
    st = _state()
    _note(st, "Popularity floor: " + why)
    _save_state(st)
    return {"level": level, "changed": True, "why": why}


def due() -> dict:
    """Timed job (hourly, per account; acts once a day): the floor's daily step, then one self-correction round."""
    now = utcnow()
    st = _state()
    today = now.date().isoformat()
    if st.get("due_day") == today:
        return {"done": False}
    out = {"done": True}
    try:
        step = floor_due(now)
        if step.get("changed"):
            out["floor"] = step["level"]
    except Exception:  # noqa: BLE001
        log.exception("plan: the floor's daily step")
    try:
        out["fix"] = correct(now)
    except Exception:  # noqa: BLE001
        log.exception("plan: self-correction")
    st = _state()
    st["due_day"] = today
    _save_state(st)
    return out


def plan_due() -> dict:
    """The timed job under its own name (the scheduler names a job after its function)."""
    return due()


# ---------------------------------------------------------------- the dashboard's addresses
def router():
    from fastapi import APIRouter, HTTPException
    from pydantic import BaseModel, Field

    r = APIRouter()

    class PlanIn(BaseModel):
        horizon: str | None = Field(None, max_length=10)  # YYYY-MM-DD ("" = back to 31 Dec of next year)
        auto: bool | None = None  # fix a shortfall by itself (this account's own on/off)

    class UndoIn(BaseModel):
        source_id: int

    class OwnFloorIn(BaseModel):
        on: bool  # "only popular videos" for this account (its own on/off; the level moves by itself)

    class FloorIn(BaseModel):
        on: bool | None = None
        level: int | None = Field(None, ge=0, le=len(LEVELS) - 1)  # a level set by hand stays until auto is true again
        auto: bool | None = None

    @r.get("/api/plan")
    def plan_get():
        return status_cached()

    @r.post("/api/plan")
    def plan_set(body: PlanIn):
        from . import acl

        if body.auto is not None:
            acl.need(PERM_FIX)
        try:
            save(body.horizon, body.auto)
        except ValueError as e:
            raise HTTPException(400, str(e) if "last day" in str(e) else "Write the last day like 2027-12-31.")
        return status_cached(fresh=True)

    @r.post("/api/plan/undo")
    def plan_undo(body: UndoIn):
        try:
            undo(body.source_id)
        except ValueError as e:
            raise HTTPException(404, str(e))
        return status_cached(fresh=True)

    @r.post("/api/plan/floor")
    def plan_floor_own(body: OwnFloorIn):
        """The account's own switch: cut only popular source videos, or every video of its sources."""
        set_floor(on_=body.on)
        return status_cached(fresh=True)

    @r.post("/api/admin/plan/floor")
    def plan_floor(body: FloorIn):
        """Super Admin, for the copy being viewed: the popularity floor on / off, a level by hand, or back to automatic."""
        if body.level is not None:
            set_floor(level=body.level, manual=True, why="set by the Super Admin")
        if body.auto:
            set_floor(manual=False)
        if body.on is not None:
            set_floor(on_=body.on)
        return status_cached(fresh=True)

    return r
