"""YouTube's bot check on the helper PC: back off instead of hammering.

30 Nov 2026: from 13:12 YouTube answered every download of the helper PC with "Sign in to confirm you're not a bot".
The helper tried each clip 3 times about 20 s apart: 130 failed attempts, 42 clips "failed". Asking again and again
from a flagged address only makes the block last longer, and it burned every clip's 3 tries.

Now, per account (setting KEY in the account's own copy):
* a helper's failure report that is the bot check (main.worker_fail; ingest.is_bot_block, or the helper's own plain
  words for it, MARK) does not count against the clip — the try is given back, the clip keeps waiting — and starts a
  PAUSE: no job that asks YouTube for anything is handed to helpers until it ends (main._collect_jobs: the "source"
  download of a waiting clip — that is also how a re-make gets its source —, the long video's segments, and "analyze",
  which reads replays / comments / captions from the same address), and story films that use the channel's own videos
  (the film maker downloads them from YouTube: films.helper_jobs holds them, films.failed gives the try back and calls
  hit(), worker/film_maker._yt obeys the helper's own wait). Reels, voice-overs, scripts, films from free Commons
  pictures only and saving videos on the PC go on;
* the first pause is 2 hours; every bot check that follows a pause doubles it, up to 12 hours; ONE successful download
  ends the series. After a pause the downloads start gently: one at a time (the next only when the one before is in,
  or 15 minutes later) until that first success;
* during a pause nothing is marked failed for this reason, the 24-hour "no helper fetched this" rule and the 6-hour
  analysis rule wait (scheduler.sweep_stale), the watchdog's retry does not spend a try on a clip that needs a
  download, and the look re-make starts no full re-make. Uploads of videos that are already made never look here;
* clips that already failed with exactly this reason are put back to be fetched ONCE (requeue_due, timed): only
  that note, only clips not on YouTube, oldest first, and only as many as keep at most REQUEUE_BATCH waiting.
The owner sees one calm line while it lasts (line(): the home page); nothing asks him to do anything.
"""
import json
import logging
import threading
from datetime import datetime, timedelta

from .db import Clip, Project, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)

KEY = "yt_bot_pause"  # {"until", "step", "hits", "last_hit", "probe", "cleared"}
FIRST = timedelta(hours=2)
LONGEST = timedelta(hours=12)
PROBE_WAIT = timedelta(minutes=15)  # after a pause: the next download is handed out when the one before is in, or after this
REQUEUE_BATCH = 3  # failed clips put back so that at most this many wait for their download
MARK = "(bot check)"  # the helper's own words for it (ingest.friendly_error): "YouTube blocked this server (bot check). ..."
FAILED_NOTE = "The helper PC could not get this video"  # how main.worker_fail starts the note of a clip it gave up on
LINE = ("YouTube is asking this PC to prove it is not a robot; downloads are paused until {when}. "
        "Videos already made keep going out.")
_lock = threading.RLock()


def is_bot(text) -> bool:
    """Is this error (yt-dlp's own words, or a helper's report of it) YouTube's bot check?"""
    from .ingest import is_bot_block

    m = str(text or "")
    return is_bot_block(m) or MARK in m


def _dt(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "")) if v else None
    except ValueError:
        return None


def state() -> dict:
    try:
        v = json.loads(get_setting(KEY) or "{}")
    except (TypeError, ValueError):
        v = {}
    return v if isinstance(v, dict) else {}


def _save(st: dict):
    set_setting(KEY, json.dumps(st))


def pause_for(step: int) -> timedelta:
    """How long the pause number `step` of a series lasts: 2 h, 4 h, 8 h, 12 h, 12 h ..."""
    return min(FIRST * (2 ** max(0, int(step) - 1)), LONGEST)


def until(now: datetime | None = None) -> datetime | None:
    """When the running pause ends (None = no pause is running)."""
    t = _dt(state().get("until"))
    return t if t is not None and (now or utcnow()) < t else None


def active(now: datetime | None = None) -> bool:
    return until(now) is not None


def hit(now: datetime | None = None, what: str = "") -> dict:
    """A helper met the bot check. Starts a pause (longer when it follows another); inside a running pause it only
    counts (a download that was already on its way when the pause began)."""
    now = now or utcnow()
    with _lock:
        st = state()
        t = _dt(st.get("until"))
        if t is not None and now < t:
            st["hits"] = int(st.get("hits") or 0) + 1
            _save(st)
            return {"started": False, "until": t, "step": int(st.get("step") or 1)}
        step = int(st.get("step") or 0) + 1
        end = now + pause_for(step)
        st.update(until=end.isoformat(), step=step, hits=1, last_hit=now.isoformat(), probe=None)
        _save(st)
    log.warning("YouTube bot check on the helper (%s): downloads paused until %s UTC (pause %s of this series)",
                what or "download", end.strftime("%Y-%m-%d %H:%M"), step)
    return {"started": True, "until": end, "step": step}


def success(now: datetime | None = None) -> bool:
    """A download came in. Outside a pause it ends the series (the next bot check starts at 2 hours again). Inside a
    running pause it changes nothing: that download was handed out before the pause began."""
    now = now or utcnow()
    with _lock:
        st = state()
        if not st.get("step"):
            return False
        t = _dt(st.get("until"))
        if t is not None and now < t:
            return False
        _save({"cleared": now.isoformat()})
    log.info("YouTube downloads work again on the helper: the pause series is over")
    return True


def allowed(now: datetime | None = None) -> int | None:
    """How many jobs that ask YouTube may be handed out in this poll: None = as usual, 0 = a pause is running (or the
    one download sent after a pause is still out), 1 = the next single download after a pause."""
    now = now or utcnow()
    st = state()
    if not st.get("step"):
        return None
    t = _dt(st.get("until"))
    if t is not None and now < t:
        return 0
    p = _dt(st.get("probe"))
    return 0 if p is not None and now - p < PROBE_WAIT else 1


def sent(now: datetime | None = None):
    """main._collect_jobs handed out the single download after a pause: the next waits for its answer."""
    with _lock:
        st = state()
        if st.get("step"):
            st["probe"] = (now or utcnow()).isoformat()
            _save(st)


CAREFUL_FOR = timedelta(hours=24)  # after a pause ended: how long the give-up rules still wait for the first download


def waits(now: datetime | None = None) -> bool:
    """Downloads are held back right now (a pause, or the careful start after one): rules that give up on a clip
    because no helper fetched it in time must wait too. Not for ever: a day after the pause ended without one
    download coming in (helper switched off, nothing to fetch) those rules count again."""
    st = state()
    if not st.get("step"):
        return False
    t = _dt(st.get("until"))
    return t is None or (now or utcnow()) < t + CAREFUL_FOR


def line(now: datetime | None = None) -> dict | None:
    """The one line for the owner while a pause runs (None = nothing to say)."""
    t = until(now)
    if t is None:
        return None
    return {"until": t.isoformat() + "Z", "text": LINE.format(when=t.strftime("%H:%M UTC on %d %b")), "step": int(state().get("step") or 1)}


def requeue_due(now: datetime | None = None, limit: int = REQUEUE_BATCH) -> dict:
    """Timed job (every 10 minutes, per account): clips that FAILED with the bot check as the reason go back to be
    fetched — once each (Clip.kw["bot_requeued"]), never one that is on YouTube, the oldest first, and only as many as
    keep at most `limit` clips waiting for their download; never while a pause is running. Every clip put back gets the
    channel's next free daily slot (watchdog.daily_slot under SLOT_LOCK): its old time may have been taken meanwhile."""
    from sqlalchemy import update

    now = now or utcnow()
    out = {"requeued": 0, "left": 0, "why": ""}
    if active(now):
        out["why"] = "a pause is running"
        return out
    with SessionLocal() as s:
        rows = [c for c in s.query(Clip).filter(Clip.status == "failed", Clip.youtube_id.is_(None),
                                                Clip.error.like(FAILED_NOTE + "%")).order_by(Clip.id).limit(500)
                if MARK in (c.error or "") and not (c.kw or {}).get("bot_requeued") and not c.pc_item_id]
        if not rows:
            return out
        waiting = (s.query(Clip).join(Project, Project.id == Clip.project_id)
                   .filter(Clip.status == "fetching", (Project.mode.is_(None)) | (Project.mode != "original")).count())
        room = max(0, int(limit) - waiting)
        if allowed(now) is not None:
            room = min(room, 1)  # after a pause: one at a time until the first download is in
        for c in rows[:room]:
            mark = dict(c.kw or {})
            mark["bot_requeued"] = now.isoformat() + "Z"
            vals = dict(status="fetching", error=None, fetch_tries=0, job_lease=None, fetch_since=now, kw=mark)
            # ALWAYS a fresh slot: a failed clip does not hold its time ("failed" is not in autopilot.HOLDS_SLOT), so newer
            # clips may have taken it — keeping it double-booked minutes and over-filled days
            from .autopilot import SLOT_LOCK
            from .watchdog import daily_slot

            with SLOT_LOCK:
                try:
                    vals["publish_at"] = daily_slot(s, c)
                except Exception:  # noqa: BLE001  (no slot could be found: it comes back without a time, never on a taken one)
                    log.exception("bot pause: a new slot for clip %s", c.id)
                    vals["publish_at"] = None
                r = s.execute(update(Clip).where(Clip.id == c.id, Clip.status == "failed", Clip.youtube_id.is_(None)).values(**vals))
                s.commit()
            out["requeued"] += r.rowcount
        out["left"] = len(rows) - out["requeued"]
    if out["requeued"]:
        log.info("bot pause: %s clip(s) that had failed on YouTube's bot check wait for their download again (%s left)",
                 out["requeued"], out["left"])
    return out
