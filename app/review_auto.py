"""Clips waiting for the owner's approval (a source with "Review first", or a viral pick) go up by themselves when the
owner does not answer in time (owner, 2026-12-06: wait 2 hours for my approval, then let everything upload).

Every 15 minutes: a rendered clip that has waited `review_auto_hours` (default 2; 0 = never by itself) is approved with
the same code as the Approve button (next free slot, quality gate, destination). What the quality gate refuses stays in
Clips -> Review for the owner. Accounts where the administrator switched "Automatic upload without review" off are
never touched.
"""
import logging
import os
from datetime import datetime, timedelta

from .db import Clip, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
DEFAULT_HOURS = 2
BATCH = 10  # clips approved in one round (the next round takes the rest)
MAX_TRIES = 3  # refused this often, a clip stays in review for the owner


def hours() -> float:
    raw = get_setting("review_auto_hours")
    try:
        return max(0.0, min(float(raw), 168.0)) if raw not in (None, "") else float(DEFAULT_HOURS)
    except ValueError:
        return float(DEFAULT_HOURS)


def set_hours(h: float) -> float:
    set_setting("review_auto_hours", str(max(0.0, min(float(h), 168.0))))
    return hours()


def _tried(cid: int):
    """Count a refused try on the clip: after MAX_TRIES it is left alone (the same ten refused clips must never block the line)."""
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        if c is not None:
            kw = dict(c.kw or {})
            kw["auto_try"] = int(kw.get("auto_try") or 0) + 1
            c.kw = kw
            s.commit()


def review_auto_due() -> dict:
    """Timed job (every copy): approve review clips that have waited long enough."""
    from . import acl, tenant

    if tenant.current() != tenant.OWNER:
        return {"skipped": "owner only"}  # customers' review-first sources wait for their own approval
    h = hours()
    if h <= 0:
        return {"skipped": "off"}
    if not acl.auto_upload():
        return {"skipped": "administrator requires approval"}
    now = utcnow()
    cutoff = now - timedelta(hours=h)
    ids = []
    with SessionLocal() as s:
        for c in s.query(Clip).filter(Clip.status == "rendered", Clip.created_at <= cutoff).order_by(Clip.id).limit(400):
            kw = c.kw or {}
            if kw.get("film") or int(kw.get("auto_try") or 0) >= MAX_TRIES:
                continue  # a film waits for its own OK; a clip refused 3 times is left for the owner (never blocks the rest)
            try:  # the wait counts from the render (a clip the owner edited and made again starts its 2 hours again)
                made = datetime.utcfromtimestamp(os.path.getmtime(c.output_path))
            except (OSError, TypeError):
                continue
            if made <= cutoff:
                ids.append(c.id)
            if len(ids) >= BATCH:
                break
    done = failed = 0
    if not ids:
        return {"approved": 0}
    from fastapi import HTTPException

    from . import main

    for cid in ids:
        try:
            main.approve_clip(cid, main.ApproveIn())
            done += 1
        except HTTPException as e:  # refused (quality gate, not rendered...): stays for the owner's review
            failed += 1
            _tried(cid)
            log.info("auto-approve: clip %s stays in review: %s", cid, str(e.detail)[:120])
        except Exception:  # noqa: BLE001
            failed += 1
            _tried(cid)
            log.exception("auto-approve: clip %s", cid)
    return {"approved": done, "stayed": failed}
