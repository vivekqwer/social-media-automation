"""The waiting line goes in the order of what works (owner, 2026-12-06: more of what gets views, less of what does not).

Once a day, in every copy where "Analytics se topics" auto-tune is on and enough numbers exist (app/learn.py model):
every waiting clip that is NOT on YouTube yet and goes live more than 48 h from now gets a score from the views its
source and its topic words earned on this channel (ratio to the channel's usual views per day). The same set of
publish times is handed out again, best score first. Nothing is removed or made again, no YouTube call is made
(clips already on YouTube keep their time), and a second run the same day changes nothing.
"""
import logging
from datetime import timedelta

from sqlalchemy import update

from .db import Channel, Clip, Project, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
LEAD_H = 48  # clips due sooner are being made / uploaded: they stay
KEY = "perf_order_day"


def clip_score(clip_words, source_id, words: dict, sources: dict) -> float:
    """Average of the best topic-word ratio and the source's ratio (1.0 = the channel's usual, when nothing is known)."""
    parts = []
    hits = [words[w] for w in (clip_words or ()) if w in words]
    if hits:
        parts.append(max(hits))
    if source_id in sources:
        parts.append(sources[source_id])
    return round(sum(parts) / len(parts), 1) if parts else 1.0


def order_by_score(items: list) -> list:
    """items: [(clip_id, score)] in their current time order -> clip ids best score first, equal scores keep their order."""
    return [cid for _i, (cid, _s) in sorted(enumerate(items), key=lambda x: (-x[1][1], x[0]))]


def reorder_due(force: bool = False) -> dict:
    """Timed job (hourly, every copy; works once a day)."""
    from . import learn

    today = utcnow().strftime("%Y-%m-%d")
    if not force and get_setting(KEY) == today:
        return {"skipped": "done today"}
    if not learn.enabled():
        return {"skipped": "auto-tune is off"}
    m = learn.current()
    if not m or not m.get("enough"):
        return {"skipped": "not enough numbers yet"}
    words = {g["key"]: g["ratio"] for g in m.get("words") or []}
    sources = {g["key"]: g["ratio"] for g in m.get("sources") or []}
    if not words and not sources:
        set_setting(KEY, today)
        return {"moved": 0, "why": "no group is big enough yet"}
    now = utcnow()
    moved = 0
    with SessionLocal() as s:
        viral = {i for (i,) in s.query(Channel.id).filter(Channel.kind == "viral")}
        dests = [d for (d,) in s.query(Clip.destination_id).filter(
            Clip.status.in_(["queued", "rendered"]), Clip.youtube_id.is_(None), Clip.publish_at > now + timedelta(hours=LEAD_H)).distinct()]
        for dest in dests:
            rows = s.query(Clip).filter(Clip.destination_id == dest, Clip.status.in_(["queued", "rendered"]),
                                        Clip.youtube_id.is_(None), Clip.publish_at > now + timedelta(hours=LEAD_H))                 .order_by(Clip.publish_at, Clip.id).all()
            items, times = [], []
            for c in rows:
                p = s.get(Project, c.project_id)
                if (c.kw or {}).get("basis") or (c.kw or {}).get("film") or (p is not None and p.channel_ref in viral):
                    continue  # these follow their own times
                w = learn.words_of(c.title, c.tags, (c.kw or {}).get("items"), skip=(p.channel if p else "") or "")
                items.append((c.id, clip_score(w, p.channel_ref if p else None, words, sources)))
                times.append(c.publish_at)
            if len(items) < 2:
                continue
            new_order = order_by_score(items)
            was = {c.id: c.publish_at for c in rows}
            for cid, t in zip(new_order, times):  # the same times, best clip first
                if was[cid] == t:
                    continue
                r = s.execute(update(Clip).where(Clip.id == cid, Clip.youtube_id.is_(None), Clip.publish_at == was[cid])
                              .values(publish_at=t))
                moved += r.rowcount
            s.commit()
    set_setting(KEY, today)
    log.info("waiting line ordered by what works: %s clip(s) moved", moved)
    return {"moved": moved}
