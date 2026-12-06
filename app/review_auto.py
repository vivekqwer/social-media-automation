"""Clips waiting for the owner's approval (a source with "Review first", or a viral pick) go up by themselves when the
owner does not answer in time (owner, 2026-12-06: wait 2 hours for my approval, then let everything upload).

Every 15 minutes: a rendered clip that has waited `review_auto_hours` (default 2; 0 = never by itself) is approved with
the same code as the Approve button (next free slot, quality gate, destination). What the quality gate refuses stays in
Clips -> Review for the owner. Accounts where the administrator switched "Automatic upload without review" off are
never touched.
"""
import logging
from datetime import timedelta

from .db import Clip, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
DEFAULT_HOURS = 2
BATCH = 10  # clips approved in one round (the next round takes the rest)


def hours() -> float:
    raw = get_setting("review_auto_hours")
    try:
        return max(0.0, min(float(raw), 168.0)) if raw not in (None, "") else float(DEFAULT_HOURS)
    except ValueError:
        return float(DEFAULT_HOURS)


def set_hours(h: float) -> float:
    set_setting("review_auto_hours", str(max(0.0, min(float(h), 168.0))))
    return hours()


def review_auto_due() -> dict:
    """Timed job (every copy): approve review clips that have waited long enough."""
    from . import acl

    h = hours()
    if h <= 0:
        return {"skipped": "off"}
    if not acl.auto_upload():
        return {"skipped": "administrator requires approval"}
    cutoff = utcnow() - timedelta(hours=h)
    with SessionLocal() as s:
        ids = [c.id for c in s.query(Clip).filter(Clip.status == "rendered", Clip.created_at <= cutoff)
               .order_by(Clip.id).limit(BATCH).all()]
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
            log.info("auto-approve: clip %s stays in review: %s", cid, str(e.detail)[:120])
        except Exception:  # noqa: BLE001
            failed += 1
            log.exception("auto-approve: clip %s", cid)
    return {"approved": done, "stayed": failed}
