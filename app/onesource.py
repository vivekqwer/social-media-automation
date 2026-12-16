"""One Short per source video (owner, 14 Dec 2026).

Foody's views fell from ~1,000 a day to ~100 a day from 3 Dec 2026 while every source video gave the channel 2-3
Shorts. Several Shorts of one video look like the same video again (reused / repetitive content), so with this switch
on a channel gets at most ONE Short of each source video:
  * new clips: a source makes one clip of a video (whatever its "clips per video" says), and none when another source
    already made a clip of the same YouTube video for the same channel (autopilot._make_clips);
  * waiting clips: the timed job (every hour) parks the extra ones — the one that goes first keeps its place, the rest
    become drafts whose note starts with NOTE (nothing is deleted; "Parked, not used" is never put back by itself);
    the hourly re-spacing (tuneups.respace_waiting) closes the freed days;
  * the last gate before an upload (scheduler._process_queue): a clip whose video is already on the channel is parked.

Videos from the PC folder that were cut from a source video count too (16 Dec 2026).

Never touched: my own videos (Upload my video, original reels, my own recordings in the PC folder), films and long compilations,
a parked clip the owner brought back by hand (Render, then Approve: kw "one_src_parked" marks it), videos already
on YouTube.

Setting one_per_source: "1" on, "0" off. The owner's copy starts ON (migrate, once), customers start OFF.
"""
import logging

from sqlalchemy import update

from .db import Clip, PcItem, Project, SessionLocal, get_setting, set_setting

log = logging.getLogger(__name__)

KEY = "one_per_source"
NOTE = "Parked, not used: one Short per source video"
WAITING = ("rendered", "queued")  # parked by the timed job (a clip being fetched / rendered is judged when it is done)
ON_CHANNEL = ("uploading", "uploaded")


def on() -> bool:
    return get_setting(KEY) == "1"


def migrate() -> str:
    """Once, at start-up, in the owner's copy: ON (the owner asked, 14 Dec 2026). A later choice is never changed."""
    from . import tenant

    with tenant.use(tenant.OWNER):
        cur = get_setting(KEY)
        if cur is None:
            cur = "1"
            set_setting(KEY, cur)
            log.info("one Short per source video: ON for the owner")
        return cur


def exempt(c: Clip, p: Project | None) -> bool:
    """Clips this rule never looks at."""
    if p is None or p.mode in ("original", "own", "film"):
        return True
    kw = c.kw if isinstance(c.kw, dict) else {}
    return bool(kw.get("long") or kw.get("film"))


def video_key(p: Project) -> str:
    return (p.video_id or "").strip() or f"p{p.id}"


def _others(s, c: Clip, p: Project) -> list:
    """Other live clips of the same source video for the same channel (any project that has the same YouTube video)."""
    from .autopilot import LIVE_STATES

    vid = (p.video_id or "").strip()
    q = s.query(Clip, Project).join(Project, Clip.project_id == Project.id).filter(
        Clip.id != c.id, Clip.status.in_(LIVE_STATES), Clip.removed_at.is_(None))
    q = q.filter(Project.video_id == vid) if vid else q.filter(Clip.project_id == p.id)
    out = []
    for o, op in q.all():
        if (o.destination_id or 0) != (c.destination_id or 0) or exempt(o, op):
            continue
        if o.reuploaded_as == c.id or c.reuploaded_as == o.id:
            continue  # a re-upload of a removed video is the same Short, not a second one
        out.append(o)
    return out


def brought_back(c: Clip) -> bool:
    """Parked by this rule once, and the owner put it back in the line by hand: never parked again."""
    return bool(isinstance(c.kw, dict) and c.kw.get("one_src_parked"))


def live_on_channel(o: Clip) -> bool:
    """Up on YouTube and still there (a removed / rejected / blocked / private one does not count)."""
    st = (o.yt_state or "").lower()
    return o.status in ON_CHANNEL and not st.startswith(("removed", "rejected", "blocked", "deleted", "private"))


def shown_elsewhere(s, c: Clip) -> bool:
    """For the daily un-park job: another Short of this clip's video is already live or waiting for the channel."""
    if not on():
        return False
    p = s.get(Project, c.project_id) if c.project_id else None
    if p is None or exempt(c, p) or brought_back(c):
        return False
    return bool(_others(s, c, p))


def _park(s, c: Clip, other: Clip, why: str) -> bool:
    """False = it started to upload in the meantime: left alone."""
    how = "Clips → From my PC → Show again, then Approve" if c.pc_item_id else "press Render, then Approve"
    note = (f"{NOTE}: clip #{other.id} of the same video {why}, so this one would look like a repeat on the "
               "channel. Nothing was deleted — to use it anyway: " + how + ".")
    done = s.execute(update(Clip).where(Clip.id == c.id, Clip.status == c.status, Clip.youtube_id.is_(None)).values(
        status="draft", autoqueue=False, publish_at=None, error=note,
        kw={**(c.kw if isinstance(c.kw, dict) else {}), "one_src_parked": True}))
    if done.rowcount != 1:
        return False
    s.refresh(c)
    if c.pc_item_id:
        from .pcfolder import set_aside

        set_aside(s, c, note)
    return True


def made_already(s, p: Project, destination_id) -> bool:
    """Before a source makes clips: another project of the same YouTube video already has a live clip for this
    channel (two sources found the same video)."""
    probe = Clip(id=-1, project_id=p.id, destination_id=destination_id)
    return bool(_others(s, probe, p))


def upload_ok(s, c: Clip, p: Project | None) -> bool:
    """The last gate before an upload. False = parked (committed)."""
    if not on() or exempt(c, p) or brought_back(c):
        return True
    up = [o for o in _others(s, c, p) if live_on_channel(o)]
    if not up:
        return True
    _park(s, c, up[0], "is already on the channel")
    s.commit()
    log.info("clip %s parked at upload: clip %s of the same video is on the channel", c.id, up[0].id)
    return False


def sweep(dry: bool = False) -> dict:
    """Timed job (every hour, every copy where it is on): park the extra waiting Shorts of each source video."""
    from datetime import datetime

    out = {"parked": 0, "kept": 0, "ids": []}
    if not on():
        return out
    far = datetime(9999, 1, 1)
    with SessionLocal() as s:
        rows = s.query(Clip, Project).join(Project, Clip.project_id == Project.id).filter(
            Clip.status.in_(WAITING), Clip.removed_at.is_(None)).all()
        lost = {i for (i,) in s.query(PcItem.id).filter(PcItem.missing_at.isnot(None))}  # its file is gone from the PC: never "first"
        groups: dict = {}
        for c, p in rows:
            if exempt(c, p) or brought_back(c):
                continue
            groups.setdefault((c.destination_id or 0, video_key(p)), []).append((c, p))
        for (_did, _vk), items in groups.items():
            items.sort(key=lambda cp: (cp[0].pc_item_id in lost, cp[0].publish_at or far, cp[0].id))
            first_c, first_p = items[0]
            up = [o for o in _others(s, first_c, first_p) if live_on_channel(o)]
            if up:
                park, why, by = items, "is already on the channel", up[0]
            else:
                park, why, by = items[1:], "goes up first", first_c
                out["kept"] += 1
            for c, _p in park:
                if dry or _park(s, c, by, why):
                    out["ids"].append(c.id)
        out["parked"] = len(out["ids"])
        if not dry:
            s.commit()
    if out["parked"] and not dry:
        log.info("one Short per source video: parked %s waiting clip(s)", out["parked"])
        try:
            from .permissions import _activity

            _activity("clips.park", f"One Short per source video: parked {out['parked']} extra waiting clip(s) "
                                    f"of videos that already have a Short (nothing deleted)")
        except Exception:  # noqa: BLE001
            pass
    return out
