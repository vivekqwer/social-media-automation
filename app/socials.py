"""Links to the channel's other social accounts in every video text (the owner's wish, 2026-12-11).

YouTube description, Instagram / Facebook caption and Threads post each get a short "Follow" block with the OTHER
accounts (never a link to the platform itself). Setting "social_links" {youtube, instagram, facebook, threads} per account
(My channels -> Social links); the owner's own copy starts with Foodfallen's four accounts, other accounts with none."""
import json
import re

from .db import get_setting, set_setting

KEY = "social_links"
PLATFORMS = ("youtube", "instagram", "instagram2", "facebook", "threads", "pinterest")
NAMES = {"youtube": "YouTube", "instagram": "Instagram", "instagram2": "Instagram", "facebook": "Facebook", "threads": "Threads", "pinterest": "Pinterest"}
LABELS = {**NAMES, "instagram2": "Instagram (second account)"}  # the dashboard's field names
OWNER_DEFAULT = {
    "youtube": "https://www.youtube.com/@Foodfallen",
    "instagram": "https://www.instagram.com/rajif_ood",
    "instagram2": "https://www.instagram.com/rajis_tudio",
    "facebook": "https://www.facebook.com/foodfallen",
    "threads": "https://www.threads.com/@rajif_ood",
    "pinterest": "https://www.pinterest.com/funnygunction",
}
HEAD = "Follow us everywhere:"
BLOCK_RE = re.compile(r"\n*" + re.escape(HEAD) + r"\n(?:(?:YouTube|Instagram|Facebook|Threads|Pinterest): \S+\n?)+")
DESC_MAX = 4900
URL_RE = re.compile(r"^https?://[^\s<>\"']{4,200}$")


def links() -> dict:
    raw = get_setting(KEY)
    if raw:
        try:
            v = json.loads(raw) or {}
            return {k: str(v.get(k) or "").strip() for k in PLATFORMS}
        except ValueError:
            pass
    try:
        from . import tenant

        if tenant.current() == tenant.OWNER:
            return dict(OWNER_DEFAULT)
    except Exception:  # noqa: BLE001
        pass
    return {k: "" for k in PLATFORMS}


def save(new: dict) -> dict:
    out = {}
    for k in PLATFORMS:
        u = str((new or {}).get(k) or "").strip()
        if u and not u.startswith("http"):
            u = "https://" + u
        if u and not URL_RE.match(u):
            raise ValueError(f"{LABELS[k]}: that is not a web address")
        out[k] = u
    set_setting(KEY, json.dumps(out))
    return out


def _short(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url).rstrip("/")


def lines(skip: str, short: bool = False) -> list[str]:
    """'Name: link' for every other account that is filled in."""
    ls = links()
    return [f"{NAMES[k]}: {_short(ls[k]) if short else ls[k]}" for k in PLATFORMS if k != skip and ls.get(k)]
    # a second Instagram account is named in Instagram captions too (it is another account, not this one)


def block(skip: str) -> str:
    ls = lines(skip)
    return (HEAD + "\n" + "\n".join(ls)) if ls else ""


def strip(text: str) -> str:
    return BLOCK_RE.sub("", text or "")


def _cut(s: str, n: int) -> str:
    return s.encode()[:max(0, n)].decode(errors="ignore")


def with_links(desc: str | None, skip: str = "youtube") -> str:
    """The YouTube description with exactly one up-to-date Follow block, before the source's own description (so it is
    never cut off), within YouTube's byte limit."""
    d = desc or ""
    mark = "\n\n--- Original description ---"
    head, tail = d.split(mark, 1) if mark in d else (d, None)
    head = strip(head).rstrip()
    b = block(skip)
    if b and tail is None and len(head.encode()) + len(b.encode()) + 2 > DESC_MAX:
        return d  # no room: the video's own text (a film's photo / footage credits) is never cut for the links
    if b:
        head = _cut(head, DESC_MAX - len(b.encode()) - 2)
        head = head + ("\n\n" if head.strip() else "") + b
    return _cut(head + (mark + tail if tail is not None else ""), DESC_MAX).rstrip()


def caption_line(skip: str) -> str:
    """One line for a short post (Instagram / Facebook caption, Threads)."""
    ls = lines(skip, short=True)
    return ("Follow: " + " | ".join(ls)) if ls else ""


def status() -> dict:
    out = {"links": links(), "platforms": [{"key": k, "name": LABELS[k]} for k in PLATFORMS]}
    try:
        out["backfill"] = backfill_status()
    except Exception:  # noqa: BLE001
        out["backfill"] = None
    return out


# ---------------------------------------------------------------- old videos: the Follow block added on YouTube
# The owner's wish (2026-12-12): videos already on the channel get the links too. A timed job (every hour, owner's copy
# by default; setting "links_backfill" on/off) adds the block to BACKFILL_PER_RUN videos a run and BACKFILL_PER_DAY a
# day, most watched first (video_stats: every video on the channel, also ones put up by hand). videos.list part=snippet
# (1 unit) then videos.update part=snippet (50 units) with title, category, tags and languages sent back exactly as
# YouTube has them; uploads first (quota.can_update / shared_room). A description that already has the block is only
# marked done. Each video is done once (setting links_backfill_done); one YouTube refuses 3 times is left alone.
BACKFILL_KEY = "links_backfill"
DONE_KEY = "links_backfill_done"
TRIES_KEY = "links_backfill_tries"
BACKFILL_PER_DAY = 20
BACKFILL_PER_RUN = 4
READS_PER_RUN = 30  # descriptions looked at a run (1 unit each), also ones that already have the block
MAX_TRIES = 3


def backfill_on() -> bool:
    v = get_setting(BACKFILL_KEY)
    if v in ("1", "0"):
        return v == "1"
    try:
        from . import tenant

        return tenant.current() == tenant.OWNER
    except Exception:  # noqa: BLE001
        return False


def _jload(key: str, empty):
    try:
        v = json.loads(get_setting(key) or "null")
        return v if isinstance(v, type(empty)) else empty
    except ValueError:
        return empty


def _day_key() -> str:
    from . import quota

    return "links_backfill_n:" + quota._pt_day()


def backfill_status() -> dict:
    from .db import SessionLocal, VideoStat

    done = set(_jload(DONE_KEY, []))
    with SessionLocal() as s:
        ids = [v for (v,) in s.query(VideoStat.video_id).all()]
    try:
        today = int(get_setting(_day_key()) or 0)
    except (TypeError, ValueError):
        today = 0
    return {"on": backfill_on(), "videos": len(ids), "done": len([v for v in ids if v in done]),
            "left": len([v for v in ids if v not in done]), "today": today, "per_day": BACKFILL_PER_DAY}


def backfill_due(limit: int | None = None) -> dict:
    from . import quota, youtube
    from .comments import _uploads_due_here
    from .db import SessionLocal, VideoStat

    out = {"done": 0, "already": 0, "skipped": 0, "failed": 0, "stopped": ""}
    if not backfill_on():
        out["stopped"] = "switched off"
        return out
    if not block("youtube"):
        out["stopped"] = "no other accounts' links filled in"
        return out
    try:
        today = int(get_setting(_day_key()) or 0)
    except (TypeError, ValueError):
        today = 0
    room = min(BACKFILL_PER_DAY - today, BACKFILL_PER_RUN if limit is None else limit)
    if room <= 0:
        out["stopped"] = "today's videos are done"
        return out
    done = set(_jload(DONE_KEY, []))
    tries = _jload(TRIES_KEY, {})
    with SessionLocal() as s:
        rows = s.query(VideoStat.video_id, VideoStat.destination_id).order_by(VideoStat.views.desc()).all()
    todo = [(v, d) for v, d in rows if v and d and v not in done and int(tries.get(v) or 0) < MAX_TRIES]
    if not todo:
        out["stopped"] = "every video has the links"
        return out

    def keep():
        set_setting(DONE_KEY, json.dumps(sorted(done)))
        set_setting(TRIES_KEY, json.dumps(tries))

    bad_dest = set()
    reads = 0
    for vid, did in todo:
        if out["done"] + out["failed"] >= room or out["failed"] >= 2 or reads >= READS_PER_RUN:
            break
        if did in bad_dest:
            continue
        if not quota.can_update(_uploads_due_here()) or not quota.shared_room(quota.COST["update"] + quota.COST["read"]):
            out["stopped"] = "today's YouTube budget is kept for uploads"
            break
        try:
            yt = youtube.comment_client(did)
        except Exception as e:  # noqa: BLE001  login lapsed / channel gone: not the video's fault, tried again later
            bad_dest.add(did)
            if not isinstance(e, youtube.NeedsReconnect):
                import logging

                logging.getLogger(__name__).warning("links on old videos, channel %s: %s", did, str(e)[:200])
            continue
        sent = False
        try:
            reads += 1
            r = yt.videos().list(part="snippet", id=vid, maxResults=1).execute()
            quota.spend("read")
            items = r.get("items") or []
            if not items:
                done.add(vid)  # gone from YouTube: nothing to do
                out["skipped"] += 1
                continue
            sn = items[0].get("snippet") or {}
            old = sn.get("description") or ""
            new = with_links(old, "youtube")
            if HEAD in old and new == old:
                done.add(vid)
                out["already"] += 1
                continue
            if new == old or not sn.get("title"):
                done.add(vid)
                out["skipped"] += 1
                continue
            if " ".join(strip(new).split()) != " ".join(strip(old).split()):
                done.add(vid)  # too long: the block would cut the video's own text (never sent shortened)
                out["skipped"] += 1
                out.setdefault("too_long", []).append(vid)
                continue
            body = {"title": sn["title"], "description": new, "categoryId": sn.get("categoryId") or "22"}
            for f in ("tags", "defaultLanguage", "defaultAudioLanguage"):
                if sn.get(f):
                    body[f] = sn[f]
            quota.spend("update")
            sent = True
            yt.videos().update(part="snippet", body={"id": vid, "snippet": body}).execute()
        except youtube.NeedsReconnect:
            bad_dest.add(did)
            continue
        except Exception as e:  # noqa: BLE001
            m = str(e)
            if "quotaExceeded" in m or "dailyLimitExceeded" in m:
                quota.exhaust()
                out["stopped"] = "YouTube's daily budget is used up"
                break
            import logging

            logging.getLogger(__name__).warning("links on old video %s: %s", vid, m[:200])
            out["failed"] += 1
            if sent:  # a refused update costs 50 units: counts as a try and toward today's videos
                tries[vid] = int(tries.get(vid) or 0) + 1
                today += 1
                set_setting(_day_key(), str(today))
            continue
        done.add(vid)
        tries.pop(vid, None)
        today += 1
        set_setting(_day_key(), str(today))
        out["done"] += 1
    keep()
    if bad_dest and not out["stopped"]:
        out["stopped"] = "the channel's login needs reconnecting (wider YouTube permission)"
    return out
