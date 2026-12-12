"""Daily food trending keywords, aimed at the USA first and at Indian viewers second (owner, 2026-12-06).

Once a day (IST) the owner's copy asks YouTube's own search suggestions what people in the USA type about food — and
about Indian food, for the Indian people living there — and saves the list under `daily_kw:<IST day>`. The same day
those words are added to the tags of videos that go live soon, and the OLD tags always stay:
  * waiting clips (not on YouTube yet) that go live within 48 h: Clip.tags in the database (free);
  * videos already on YouTube as scheduled private ones that go live within 30 h: videos.update (51 units each, at most
    DAILY_UPDATES a day, uploads' quota first).
Each clip remembers the day it got its words (kw["daily_kw"]), so every video gets the words of ITS publishing day once.
Nothing here is sent to anyone but YouTube; suggestions are public autocomplete, no paid AI.
"""
import json
import logging
import re
from datetime import timedelta

from . import tenant
from .db import Clip, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
IST = timedelta(hours=5, minutes=30)
DB_AHEAD = timedelta(hours=48)  # waiting clips due within this get the day's words in the database
YT_AHEAD = timedelta(hours=30)  # scheduled videos on YouTube due within this get them by videos.update
DAILY_UPDATES = 6  # videos.update calls a day (51 units each)
MAX_WORDS = 12  # trending phrases added to one video
TAG_BUDGET = 450  # YouTube allows 500 characters of tags in all
KEEP_DAYS = 5
SEEDS_US = ["street food", "indian street food", "indian food", "easy indian recipe", "viral food", "food hack",
            "snack recipe", "desi food", "dessert recipe", "best street food", "crispy", "homemade"]
SEEDS_PEOPLE = ["indian food in usa", "desi snacks", "indian street food usa", "indian recipe american"]  # Indians in the USA
DROP = re.compile(r"download|apk|mp3|porn|xxx|sex|\bnear me\b|\bhotel\b|\bjob|price|\bnews\b|\bmenu\b|\bshop\b", re.I)


def day_key(now=None) -> str:
    return ((now or utcnow()) + IST).strftime("%Y-%m-%d")


def _get(q: str, hl: str = "en", gl: str = "US") -> list[str]:
    """YouTube's search suggestions for q in the USA (tests replace this)."""
    from . import keywords

    return keywords._get(q, hl, gl)


def _clean(phrases) -> list[str]:
    out, seen = [], set()
    for p in phrases:
        p = re.sub(r"\s+", " ", str(p or "").lower()).strip()
        words = p.split()
        if not (2 <= len(words) <= 5) or len(p) > 30 or DROP.search(p) or p in seen:
            continue
        seen.add(p)
        out.append(p)
    return out


def research() -> dict:
    """Ask for today's words (USA first, then the Indian-in-USA seeds). Stops after 3 failed requests in a row."""
    us, people, fails = [], [], 0
    for seeds, bucket in ((SEEDS_US, us), (SEEDS_PEOPLE, people)):
        for q in seeds:
            if fails >= 3:
                break
            try:
                bucket += _get(q)
                fails = 0
            except Exception as e:  # noqa: BLE001
                fails += 1
                log.info("daily keywords: %s: %s", q, str(e)[:100])
    return {"us": _clean(us)[:40], "people": _clean(people)[:20]}


def today_words(force: bool = False) -> dict | None:
    """Today's saved list, made once a day (None when nothing could be fetched yet)."""
    key = "daily_kw:" + day_key()
    if not force:
        try:
            d = json.loads(get_setting(key) or "")
            if d.get("us"):
                return d
        except ValueError:
            pass
    d = research()
    if not d["us"]:
        return None
    d["at"] = utcnow().isoformat() + "Z"
    set_setting(key, json.dumps(d, ensure_ascii=False))
    days = sorted(set(json.loads(get_setting("daily_kw_days") or "[]") + [key]))[-KEEP_DAYS:]
    for old in set(json.loads(get_setting("daily_kw_days") or "[]")) - set(days):
        set_setting(old, "")
    set_setting("daily_kw_days", json.dumps(days))
    return d


def pick(d: dict, seed: int) -> list[str]:
    """MAX_WORDS phrases for one video: mostly USA words, some for Indians in the USA; the start moves with the clip id
    so the videos of one day do not all carry the same list."""
    us, ppl = list(d.get("us") or []), list(d.get("people") or [])
    n_us = MAX_WORDS - min(len(ppl), 4)
    out = [us[(seed * 3 + i) % len(us)] for i in range(min(n_us, len(us)))] if us else []
    out += [ppl[(seed + i) % len(ppl)] for i in range(min(4, len(ppl)))] if ppl else []
    return list(dict.fromkeys(out))


def merge_tags(old, new) -> list[str]:
    """The old tags first and always kept; new phrases appended while the 450-character budget and duplicates allow."""
    out = [str(t) for t in (old or []) if t]
    have = {t.lower() for t in out}
    used = sum(len(t) + (2 if " " in t else 0) + 1 for t in out)
    for t in new:
        cost = len(t) + (2 if " " in t else 0) + 1
        if t.lower() in have or used + cost > TAG_BUDGET:
            continue
        out.append(t)
        have.add(t.lower())
        used += cost
    return out


def apply_db(d: dict, day: str, now=None) -> int:
    """Waiting clips (not on YouTube) that go live within DB_AHEAD: today's words into Clip.tags. Returns how many."""
    now = now or utcnow()
    n = 0
    with SessionLocal() as s:
        rows = s.query(Clip).filter(Clip.status.in_(["queued", "rendered", "fetching", "rendering"]), Clip.youtube_id.is_(None),
                                    Clip.publish_at.isnot(None), Clip.publish_at <= now + DB_AHEAD).all()
        for c in rows:
            kw = dict(c.kw or {})
            if kw.get("daily_kw") == day or kw.get("film") or (kw.get("basis") == "film"):
                continue
            c.tags = merge_tags(c.tags, pick(d, c.id))
            kw["daily_kw"] = day
            c.kw = kw
            n += 1
        s.commit()
    return n


def apply_youtube(d: dict, day: str, now=None) -> int:
    """Scheduled private videos on YouTube that go live within YT_AHEAD: tags updated (old ones kept)."""
    from . import comments, quota, youtube

    now = now or utcnow()
    done = 0
    with SessionLocal() as s:
        ids = [c.id for c in s.query(Clip).filter(
            Clip.status == "uploaded", Clip.youtube_id.isnot(None), Clip.removed_at.is_(None), Clip.kept_private.isnot(True),
            Clip.publish_at.isnot(None), Clip.publish_at > now, Clip.publish_at <= now + YT_AHEAD)
            .order_by(Clip.publish_at).all()]
    for cid in ids:
        if done >= DAILY_UPDATES:
            break
        with SessionLocal() as s:
            c = s.get(Clip, cid)
            if c is None or (c.kw or {}).get("daily_kw") == day or (c.kw or {}).get("film"):
                continue
            if (c.yt_state or "ok") not in ("ok", None):
                continue
            did, vid, old_tags, hand = c.destination_id, c.youtube_id, list(c.tags or []), bool(c.meta_edited)
        tags, new_title = None, None
        try:
            if not quota.can_update(comments.uploads_waiting()):
                break
            new_tags = merge_tags(old_tags, pick(d, cid))
            res = youtube.set_tags(did, vid, new_tags, edit_title=not hand)  # a hand-edited title is left alone
            tags = new_tags
            new_title = (res or {}).get("title") if isinstance(res, dict) else None
        except youtube.NeedsReconnect:
            break
        except youtube.NotScheduled:
            pass  # gone or already public: nothing to change, it is marked so it is not asked again today
        except Exception as e:  # noqa: BLE001
            log.warning("daily keywords: video %s: %s", vid, str(e)[:150])
            if "quota" in str(e).lower():
                quota.exhaust()  # YouTube says the day's units are gone: nothing more today
                break
            with SessionLocal() as s:  # a video that fails twice is left alone for today (never retried every hour)
                c = s.get(Clip, cid)
                if c is not None:
                    kw = dict(c.kw or {})
                    kw["daily_kw_fail"] = int(kw.get("daily_kw_fail") or 0) + 1
                    if kw["daily_kw_fail"] >= 2:
                        kw["daily_kw"], kw["daily_kw_fail"] = day, 0
                    c.kw = kw
                    s.commit()
            continue
        with SessionLocal() as s:
            c = s.get(Clip, cid)
            if c is not None:
                kw = dict(c.kw or {})
                kw["daily_kw"] = day
                c.kw = kw
                if tags is not None:
                    c.tags = tags
                if new_title and new_title != c.title:
                    c.title = new_title[:100]
                s.commit()
        done += 1
    return done


def daily_due() -> dict:
    """Timed job (hourly, the owner's copy): today's words, then the videos that go live soon."""
    if tenant.current() != tenant.OWNER:
        return {"skipped": "owner only"}
    d = today_words()
    if not d:
        return {"words": 0}
    day = day_key()
    out = {"words": len(d["us"]) + len(d.get("people") or []), "db": 0, "youtube": 0}
    try:
        out["db"] = apply_db(d, day)
    except Exception:  # noqa: BLE001
        log.exception("daily keywords: waiting clips")
    try:
        out["youtube"] = apply_youtube(d, day)
    except Exception:  # noqa: BLE001
        log.exception("daily keywords: scheduled videos")
    return out
