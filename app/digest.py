"""One short message to the owner every morning (owner, 2026-12-06: "I should not have to look at the dashboard").

At 08:00 IST (the hourly job sends it once, between 08:00 and 12:00, once a day) the owner's phone / Telegram / Gmail
gets: how many videos went live yesterday and what they got, what goes live in the next 24 hours, how many days the
waiting line lasts, what failed, and a warning line only when something needs a person (line running out, failures,
uploads paused). Numbers come from the database only: no YouTube call, no quota. Silent failure is the one thing the
owner cannot see, so a day with nothing live yesterday says so loudly.
"""
import html
import logging
from datetime import timedelta

from . import tenant
from .db import Clip, Destination, SessionLocal, VideoStat, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
IST = timedelta(hours=5, minutes=30)
SEND_FROM, SEND_UNTIL = 8, 12  # IST hours: the digest goes out in this window, once a day
LOW_DAYS = 5  # a waiting line shorter than this (in days at the daily rate) is worth a warning


def _social(s, y0, today0) -> dict:
    """Yesterday on Instagram and Threads (from Clip.meta_result; no call to Meta)."""
    from datetime import datetime

    def when(v):
        try:
            return datetime.fromisoformat(str(v).rstrip("Z"))
        except (TypeError, ValueError):
            return None

    ig = th = errs = 0
    for (r,) in s.query(Clip.meta_result).filter(Clip.meta_result.isnot(None)).all():
        r = r or {}
        if (t := when(r.get("ig_at") or r.get("tried_at"))) and y0 <= t < today0:
            ig += 1 if r.get("instagram") else 0
            errs += 1 if r.get("instagram_error") else 0
        if (t := when(r.get("threads_at"))) and y0 <= t < today0:
            th += 1 if r.get("threads") else 0
            errs += 1 if r.get("threads_error") else 0
    logins = []
    if get_setting("meta_error"):
        logins.append("the Instagram login stopped working: connect again in My channels")
    if get_setting("threads_error"):
        logins.append("the Threads login stopped working: connect again in My channels")
    on = bool(get_setting("meta_token")) or bool(get_setting("threads_token"))
    line = f"Instagram: {ig} Reel(s) · Threads: {th} post(s) yesterday." if on else ""
    return {"line": line, "errors": errs, "logins": logins}


def compose(now=None) -> dict:
    """The facts of the morning, from the database: {text, problems}."""
    now = now or utcnow()
    today0 = (now + IST).replace(hour=0, minute=0, second=0, microsecond=0) - IST  # IST midnight as naive UTC
    y0 = today0 - timedelta(days=1)
    with SessionLocal() as s:
        live = s.query(Clip).filter(Clip.status == "uploaded", Clip.youtube_id.isnot(None), Clip.removed_at.is_(None))
        yesterday = live.filter(Clip.publish_at >= y0, Clip.publish_at < today0).all()
        next24 = live.filter(Clip.publish_at > now, Clip.publish_at <= now + timedelta(hours=24)).count()
        waiting = s.query(Clip).filter(Clip.status.in_(["queued", "rendered"]), Clip.youtube_id.is_(None),
                                       Clip.publish_at.isnot(None), Clip.publish_at > now).all()
        failed = s.query(Clip).filter(Clip.status == "failed").count()
        held = s.query(Clip).filter(Clip.status == "held").count()
        paused = [d.name or str(d.id) for d in s.query(Destination).filter(Destination.paused.is_(True)).all()]
        ids = [c.youtube_id for c in yesterday]
        stats = {v.video_id: v for v in s.query(VideoStat).filter(VideoStat.video_id.in_(ids))} if ids else {}
        total_views = sum(v.views or 0 for v in stats.values())
        best = max(stats.values(), key=lambda v: v.views or 0, default=None)
        channel = s.query(VideoStat).filter(VideoStat.privacy == "public").all()
        ch_views = sum(v.views or 0 for v in channel)
        last_wait = max((c.publish_at for c in waiting), default=None)
        n_wait = len(waiting)
        best_line = f"Best: {html.escape(str(best.title or '')[:60])} ({best.views or 0} views)" if best and (best.views or 0) else ""
        n_y = len(yesterday)
        social = _social(s, y0, today0)
    rate = 5.0
    try:
        import json

        rate = float((json.loads(get_setting("posts_per_day") or "{}") or {}).get("n") or 5)
    except Exception:  # noqa: BLE001
        pass
    days_left = round(n_wait / rate, 1) if rate else 0
    lines = [f"<b>Foody morning report</b>",
             f"Yesterday: {n_y} video(s) went live, {total_views} views so far." if n_y else
             "Yesterday: NO video went live.",
             best_line,
             f"Next 24 h: {next24} already scheduled on YouTube.",
             f"Waiting line: {n_wait} clip(s), about {days_left} day(s)"
             + (f", until {(last_wait + IST).strftime('%d %b')}." if last_wait else "."),
             f"Channel: {len(channel)} public videos, {ch_views} views in all.",
             social["line"]]
    problems = []
    if not n_y:
        problems.append("nothing went live yesterday: check Channels / Helper PC")
    if n_wait / max(rate, 1) < LOW_DAYS:
        problems.append(f"the waiting line is short ({days_left} days): sources may be stuck")
    if failed:
        problems.append(f"{failed} clip(s) failed (the watchdog retries what it can)")
    if held:
        problems.append(f"{held} clip(s) held after a strike")
    if paused:
        problems.append("uploads paused for " + ", ".join(html.escape(p) for p in paused))
    if social["errors"]:
        problems.append(f"{social['errors']} Instagram / Threads post(s) failed yesterday (My channels shows why)")
    for msg in social["logins"]:
        problems.append(msg)
    lines.append("Needs a person: " + "; ".join(problems) + "." if problems else "Nothing needs you.")
    return {"text": chr(10).join(x for x in lines if x), "problems": problems}


def digest_due(force: bool = False, now=None) -> dict:
    """Timed job (hourly, the owner's copy only)."""
    if tenant.current() != tenant.OWNER and not force:
        return {"skipped": "owner only"}
    now = now or utcnow()
    local = now + IST
    key = "digest_day"
    day = local.strftime("%Y-%m-%d")
    if not force and (get_setting(key) == day or not (SEND_FROM <= local.hour < SEND_UNTIL)):
        return {"skipped": "not now"}
    try:
        from . import telegram

        out = compose(now)
        set_setting(key, day)  # marked first: a failing send is never repeated every hour
        telegram.notify(out["text"])
        return {"sent": True, "problems": out["problems"]}
    except Exception:  # noqa: BLE001
        log.exception("morning report")
        return {"sent": False}
