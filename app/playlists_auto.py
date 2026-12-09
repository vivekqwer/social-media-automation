"""Playlists for the food channel, by themselves (owner, 2026-12-06: the Home tab shows playlists; the big Indian food
channels keep them). Once an hour (owner's copy, food niche): finds or makes the four playlists on the channel (Indian
Street Food, Easy Recipes, Desi Snacks, Viral Food: an existing playlist with the same name is used, never doubled) and
puts a few uploaded videos into the one that fits their title. Each video is added once (kw["playlist"]); at most
DAILY_ADDS a day (50 units each; uploads' quota first). Private/scheduled videos can be in a playlist: it is there when
they go live. Nothing is removed from YouTube, nothing is made public.
"""
import json
import logging
import re
from datetime import timedelta

from . import tenant
from .db import Clip, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
DAILY_ADDS = 8
AHEAD = timedelta(days=3)  # videos that go live within this (or are already live) are added
NAMES = ["Indian Street Food", "Easy Recipes", "Desi Snacks", "Viral Food"]
RECIPE = re.compile(r"recipe|making|how to|at home|easy|homemade|cook", re.I)
SNACK = re.compile(r"snack|chaat|samosa|pakora|pakoda|vada|pav|bhel|kachori|momo|jalebi|malpua|golgappa|pani puri|tikki|"
                   r"dosa|idli|khaman|sandwich|roll|paratha|omelet", re.I)
VIRAL = re.compile(r"viral|crazy|unbelievable|nobody|everyone|won.t believe|watch till|can.t stop|hits different", re.I)


def pick(title: str, tags=None) -> str:
    """The playlist a video belongs to: a recipe, a snack, a viral moment, else Indian Street Food."""
    text = f"{title or ''} {' '.join(str(t) for t in (tags or []))}"
    if RECIPE.search(text):
        return NAMES[1]
    if SNACK.search(text):
        return NAMES[2]
    if VIRAL.search(text):
        return NAMES[3]
    return NAMES[0]


def _day() -> str:
    from .quota import _pt_day

    return _pt_day()


def _ids(yt, dest_id: int) -> dict:
    """{name: playlist id} for the four names: saved, else found on the channel, else made (50 units each)."""
    from . import quota

    key = f"playlists:{dest_id}"
    try:
        saved = json.loads(get_setting(key) or "{}")
    except ValueError:
        saved = {}
    if all(n in saved for n in NAMES):
        return saved
    have, token = {}, None
    for _page in range(6):  # every page: a channel with many playlists must not get the four made twice
        r = yt.playlists().list(part="snippet", mine=True, maxResults=50, **({"pageToken": token} if token else {})).execute()
        quota.spend("read")
        have.update({str((i.get("snippet") or {}).get("title") or "").strip().lower(): i["id"] for i in r.get("items") or []})
        token = r.get("nextPageToken")
        if not token:
            break
    for n in NAMES:
        if n in saved:
            continue
        if n.lower() in have:
            saved[n] = have[n.lower()]
            continue
        made = yt.playlists().insert(part="snippet,status", body={
            "snippet": {"title": n, "description": n + " - Foody"}, "status": {"privacyStatus": "public"}}).execute()
        quota.spend("update")
        saved[n] = made["id"]
        set_setting(key, json.dumps(saved))  # kept at once: a later failure never makes it twice
    set_setting(key, json.dumps(saved))
    return saved


def playlists_due() -> dict:
    """Timed job (hourly, the owner's copy, food niche)."""
    if tenant.current() != tenant.OWNER:
        return {"skipped": "owner only"}
    from . import comments, creator_discovery, quota, youtube

    n = creator_discovery.niche_now()
    if not n or not n.get("food"):
        return {"skipped": "not a food channel"}
    did = n["dest_id"]
    dkey = "playlist_adds:" + _day()
    done_today = int(get_setting(dkey) or 0)
    now = utcnow()
    with SessionLocal() as s:
        from . import niche_guard
        from .db import Project

        def off(c):  # an off-topic video (McDonald's, Dubai falafel...) never goes into a playlist
            try:
                pr = s.get(Project, c.project_id)
                return bool(niche_guard.why_off(n["prof"], (pr.title if pr else "") or c.title or "", list(c.tags or [])))
            except Exception:  # noqa: BLE001
                return False

        from .tuneups import FINE_STATES

        rows, marked = [], False
        for c in s.query(Clip).filter(
                Clip.status == "uploaded", Clip.youtube_id.isnot(None), Clip.destination_id == did, Clip.removed_at.is_(None),
                Clip.kept_private.isnot(True), Clip.publish_at.isnot(None), Clip.publish_at <= now + AHEAD).order_by(Clip.publish_at.desc()).all():
            kw = c.kw or {}
            if kw.get("playlist") or kw.get("film") or c.yt_state not in FINE_STATES:
                continue
            if off(c):  # marked, so it never takes a place in the line again
                c.kw = {**kw, "playlist": "skipped-off-topic"}
                marked = True
                continue
            rows.append((c.id, c.youtube_id, c.title, list(c.tags or [])))
        if marked:
            s.commit()
    out = {"added": 0, "left": len(rows)}
    if not rows or done_today >= DAILY_ADDS:
        return out
    try:
        yt = youtube.comment_client(did)
        if not quota.can_update(comments.uploads_waiting()):
            return {**out, "skipped": "quota is for uploads"}
        ids = _ids(yt, did)
    except youtube.NeedsReconnect:
        return {**out, "skipped": "channel needs a new login"}
    except Exception as e:  # noqa: BLE001
        log.warning("playlists: %s", str(e)[:150])
        if "quota" in str(e).lower():
            quota.exhaust()
        return {**out, "skipped": "playlist lookup failed"}
    for cid, vid, title, tags in rows:
        if done_today >= DAILY_ADDS or not quota.can_update(comments.uploads_waiting()):
            break
        name = pick(title, tags)
        fail = False
        try:
            yt.playlistItems().insert(part="snippet", body={"snippet": {
                "playlistId": ids[name], "resourceId": {"kind": "youtube#video", "videoId": vid}}}).execute()
            quota.spend("update")
        except Exception as e:  # noqa: BLE001
            msg = str(e).lower()
            if "quota" in msg:
                quota.exhaust()
                break
            if "playlistnotfound" in msg or "playlist not found" in msg or ("404" in msg and "playlist" in msg):
                set_setting(f"playlists:{did}", "")  # deleted in Studio: found or made again next round, nothing counted against the clip
                break
            fail = "duplicate" not in msg  # a video already in the playlist counts as done
            log.warning("playlists: video %s: %s", vid, str(e)[:150])
        with SessionLocal() as s:
            c = s.get(Clip, cid)
            if c is None:
                continue
            kw = dict(c.kw or {})
            if fail:
                kw["playlist_fail"] = int(kw.get("playlist_fail") or 0) + 1
                if kw["playlist_fail"] >= 2:
                    kw["playlist"] = "skipped"  # never tried every hour
            else:
                kw["playlist"] = name
            c.kw = kw
            s.commit()
        if not fail:
            done_today += 1
            out["added"] += 1
            out["left"] -= 1
    set_setting(dkey, str(done_today))
    return out
