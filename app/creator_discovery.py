"""Niche-aware creator discovery for the permission inbox (switch "creators.discover", default ON).

A channel WITH a niche (app/niche_guard.profile: its niche sources or the Super Admin's niche words — Foody: food)
gets creators of that niche only:
  * candidates: today's free lists first (viral board, trending, competitor outliers), then YouTube searches of the
    niche, most viewed first, India first (regionCode IN, Hindi results; food: "indian street food", "mumbai street
    food", "food vlog hindi", ...). One search a day by itself (searched again every 2 hours until it fits the budget),
    up to SEARCHES_BIG when the Super Admin presses "Find food creators now".
  * kept only when the video is on topic (niche_guard.why_off on title + tags, and for food a dish / food word too),
    not Creative Commons (those are used by topic sources already), not a label / studio / risky title, a real video
    (90 s or more, not a stream) with MIN_VIEWS views or more.
  * one creator = their most viewed matching video; never a creator already in the inbox (any status: asked, said
    yes, said no, skipped), already a source, or on the never-use list after a strike.
  * ranked: public e-mail in the channel description first, then Indian, then views.
Creators go into the inbox with a mail about that exact video (app/permissions.compose: credit + link), then the
normal flow: e-mail look-up, sending by itself only under the account's own switch and every guard of
permissions.auto_send_due (5 a day, 2 hours apart, Gmail connected, trusted address, never twice), replies read,
plain yes -> a permission source for the niche's channel that takes the creator's most viewed videos first
(Channel.pick = "popular", popular_video_ids below).

YouTube budget: a search (100 units) only when quota.search_block() allows it AND permissions._budget_ok keeps every
waiting upload's budget; reads (1 unit) only with _budget_ok. A channel without a niche keeps the old inbox.
"""
import json
import logging
import re
from datetime import timedelta

from .db import Channel, Destination, SessionLocal, get_setting, set_setting, utcnow, main_destination

log = logging.getLogger(__name__)

KEY = "creator_discovery"  # {"days": {YYYY-MM-DD: {...}}, "qpos": n, "last": {...}}
ONCE_KEY = "creator_discovery_once"  # the owner's copy: the one big round after this release ran (when / result)
SWITCH = "creators.discover"
DAILY = 5  # new creators a day by themselves (the inbox's own limit, permissions.PER_DAY)
BIG = 25  # "Find food creators now" / the one-time round
SEARCHES_DAILY = 2  # a second search when the first found nobody with a public e-mail
SEARCHES_BIG = 4
MIN_VIEWS = 50_000
MIN_SECONDS = 90  # clips are cut from real videos, never other people's Shorts
RECENT_DAYS = 365  # searches look at videos of the last year, most viewed first
KEEP_DAYS = 14
SEED_MAX = 40  # channels in one pasted list
POPULAR_DEPTH = 100  # a permission source with pick "popular" ranks this many of the creator's latest uploads

FOOD_QUERIES = ["indian street food", "mumbai street food", "delhi street food", "famous street food india",
                "food vlog hindi", "street food", "kolkata street food", "famous food india", "hyderabad street food",
                "indian street food vlog", "स्ट्रीट फूड", "amritsar street food",
                # vendor + price videos: the vendor talks, the price starts the talk (viral Indian food Shorts, Dec 2026)
                "street food india under 50 rupees", "famous street food vendor india", "street food india 20 rupees",
                "agra street food", "lucknow street food", "indore street food"]
INDIA_RE = re.compile(r"\b(india|indian|desi|bharat|mumbai|delhi|kolkata|hyderabad|bangalore|bengaluru|chennai|lucknow|"
                      r"indore|jaipur|amritsar|punjab|punjabi|varanasi|banaras|patna|ahmedabad|surat|pune|nagpur|"
                      r"bhopal|kanpur|agra|kerala|gujarat|bihar|hindi|dhaba|thali)\b|[ऀ-ॿ]", re.I)
INDIAN_LANGS = ("hi", "mr", "bn", "ta", "te", "kn", "ml", "gu", "pa", "ur")
# food words too common in other subjects to prove a video is about food on their own
WEAK_FOOD = {"street", "sweet", "roll", "shake", "fry", "watch", "vendor", "wala", "day", "tea", "egg", "fish", "butter",
             "grill", "juice", "rice", "cake"}


# ---------------------------------------------------------------- the niche of this copy
def enabled() -> bool:
    from .hooks import on

    return on(SWITCH)


_FOOD: set | None = None


def _food_stems() -> set:
    """Dish and food words only (niche_guard.EXTRA["food"]: biryani, chaat, khana, खाना ...), never place names."""
    global _FOOD
    if _FOOD is None:
        from . import niche_guard

        _FOOD = niche_guard._stems(niche_guard.EXTRA.get("food", "") + " food khana") \
            - set().union(*(niche_guard._stems(w) for w in WEAK_FOOD))
    return _FOOD


def niche(s=None) -> dict | None:
    """The channel discovery works for: the main channel when it has a niche, else the first channel with one.
    {"dest_id", "dest_name", "label", "prof", "food", "key", "queries", "about"} — None = no niche anywhere."""
    from . import niche_guard, niches

    own = s is None
    s = s or SessionLocal()
    try:
        main = main_destination(s)
        dests = ([main] if main else []) + [d for d in s.query(Destination).order_by(Destination.id) if not main or d.id != main.id]
        for d in dests:
            prof = niche_guard.profile(s, d.id)
            if not prof or prof.get("niche") is False:  # only blocked words: no niche to look for
                continue
            keys = [ch.niche for ch in s.query(Channel).filter(Channel.destination_id == d.id, Channel.auto.is_(True),
                                                                Channel.niche.isnot(None), Channel.niche != "")]
            typed = niche_guard._admin_words().get(str(d.id)) or ""
            low = (prof["label"] + " " + typed).lower()
            food = "food" in keys or "food" in low or "khana" in low
            key = "food" if food else next((k for k in keys if k in niches.BY_KEY), None)
            if food:
                queries, about = list(FOOD_QUERIES), "Indian street food"
            elif key:
                queries, about = list(niches.BY_KEY[key]["phrases"]), niches.BY_KEY[key]["label"].lower()
            else:
                words = (typed or prof["label"]).split(",")[0].strip()
                queries, about = [words, words + " hindi"], words.lower()
            return {"dest_id": d.id, "dest_name": d.name or "", "label": prof["label"], "prof": prof, "food": food,
                    "key": key, "queries": [q for q in queries if q.strip()], "about": about[:40]}
        return None
    finally:
        if own:
            s.close()


def niche_now(s=None) -> dict | None:
    """niche() while the switch is on for this copy (None otherwise: the old inbox and viral picks stay as they were)."""
    try:
        if not enabled():
            return None
        return niche(s)
    except Exception:  # noqa: BLE001  (discovery never stops the inbox by failing)
        log.exception("creator discovery: reading the niche")
        return None


def on_topic(n: dict, title: str, tags=None) -> bool:
    """A video of this niche: shares a topic word with the channel's niche (niche_guard), and for food a food word
    that says so on its own. Nothing to judge by = not on topic (discovery is strict, unlike the guard)."""
    from . import niche_guard

    words = niche_guard._video_stems(title, tags)
    if not words or niche_guard.why_off(n["prof"], title, tags) or not words & n["prof"]["stems"]:
        return False
    return not n["food"] or bool(words & _food_stems())


def _indian(r: dict) -> bool:
    lang = str(r.get("lang") or "").lower()
    return lang.startswith(INDIAN_LANGS) or bool(INDIA_RE.search(" ".join([r.get("title") or "", r.get("channel") or ""]
                                                                          + [str(t) for t in (r.get("tags") or [])[:12]])))


# ---------------------------------------------------------------- state
def _load() -> dict:
    try:
        v = json.loads(get_setting(KEY) or "{}")
    except (TypeError, ValueError):
        v = {}
    return v if isinstance(v, dict) else {}


def _save(v: dict):
    days = v.get("days") or {}
    v["days"] = {k: days[k] for k in sorted(days)[-KEEP_DAYS:]}
    set_setting(KEY, json.dumps(v, ensure_ascii=False))


def _today() -> str:
    return utcnow().strftime("%Y-%m-%d")  # the same day the inbox counts its 5 new creators by


def _note_day(**kw):
    v = _load()
    day = v.setdefault("days", {}).setdefault(_today(), {"found": 0, "searches": 0, "queries": []})
    for k, x in kw.items():
        if k in ("found", "searches", "seeded"):
            day[k] = int(day.get(k) or 0) + int(x)
        elif k == "queries":
            day["queries"] = (day.get("queries") or []) + list(x)
        else:
            day[k] = x
    v["last"] = {"at": utcnow().isoformat() + "Z", **{k: x for k, x in kw.items() if k != "queries"}}
    _save(v)
    return day


# ---------------------------------------------------------------- YouTube
def _rows(items: list) -> list[dict]:
    from . import youtube

    out = []
    for it in items:
        sn, st = it.get("snippet") or {}, it.get("statistics") or {}
        out.append({"video_id": it.get("id"), "title": sn.get("title", ""), "channel": sn.get("channelTitle", ""),
                    "channel_id": sn.get("channelId", ""), "published": sn.get("publishedAt", ""),
                    "tags": (sn.get("tags") or [])[:12], "lang": sn.get("defaultAudioLanguage") or sn.get("defaultLanguage") or "",
                    "views": int(st.get("viewCount") or 0),
                    "duration": youtube._iso_seconds((it.get("contentDetails") or {}).get("duration", "") or ""),
                    "cc": (it.get("status") or {}).get("license") == "creativeCommon"})
    return out


def _videos(ids: list[str]) -> list[dict]:
    """Title, tags, views, length and licence of up to 50 videos at a time (1 unit each call, uploads first)."""
    from . import permissions, quota, youtube

    out = []
    for i in range(0, len(ids), 50):
        if not permissions._budget_ok(1):
            break
        try:
            r = youtube.client().videos().list(part="snippet,statistics,status,contentDetails",
                                               id=",".join(ids[i:i + 50])).execute()
            quota.spend("read")
        except Exception as e:  # noqa: BLE001
            permissions._yt_error(e, "reading videos found for the niche")
            break
        out += _rows(r.get("items", []))
    return out


def search_block() -> str:
    """'' = one search (100 units) may be made now; else why not.
    The owner and accounts with their own Google keys: the day's search budget stays (topic sources use it), but this
    search is allowed ONE more search on top of it, and it only waits when it would take the room of an upload that
    still fits today (uploads load the day's units right after the 1:30 PM IST reset, so the old "keep it for the
    waiting uploads" rule starved discovery for a week: 0 searches). Accounts on the owner's shared project keep
    the fair-turn rules of quota.search_block."""
    from . import permissions, quota

    if quota.on_shared_budget():
        why = quota.search_block()
        if why:
            return why
        if not permissions._budget_ok(quota.COST["search"] + quota.COST["read"]):
            return "today's YouTube budget is kept for the uploads that wait"
        return ""
    cost = quota.COST["search"] + quota.COST["read"]
    if quota.spent_on_search() + quota.COST["search"] > quota.SEARCH_BUDGET + quota.COST["search"]:
        return "today's YouTube search budget is used (it resets at 1:30 PM IST)"
    left = quota.DAILY_UNITS - quota.used()
    fits = lambda units: max(0, (units - quota.RESERVE // 2) // quota.UPLOAD_COST)  # noqa: E731  (uploads that fit)
    if fits(left - cost) < fits(left):
        return "today's YouTube budget is kept so every upload that fits today still fits (more after the 1:30 PM IST reset)"
    if left - cost < quota.RESERVE // 2:
        return "today's YouTube budget is used (it resets at 1:30 PM IST)"
    return ""


def _search(q: str, duration: str) -> list[str]:
    from . import quota, youtube

    since = (utcnow() - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    r = youtube.client().search().list(part="id", q=q, type="video", order="viewCount", regionCode="IN",
                                       relevanceLanguage="hi", videoDuration=duration, publishedAfter=since,
                                       safeSearch="moderate", maxResults=50).execute()
    quota.spend("search")
    quota.note_search()
    quota.note_turn(True)
    return [it["id"]["videoId"] for it in r.get("items", []) if (it.get("id") or {}).get("videoId")]


def _free_rows() -> list[dict]:
    """What is already read today, at no extra search: viral board, trending lists (cached), competitor outliers."""
    from . import permissions

    rows = []
    try:
        from . import viral

        board = json.loads(get_setting("viral:" + viral.today()) or "{}")
        for bucket in ("videos", "shorts"):
            rows += list((board.get(bucket) or {}).values())
    except Exception:  # noqa: BLE001
        pass
    try:
        from .competitors import overview, trending

        for cat in ("", "26"):  # all, and Howto & Style (food, recipes): cached 6 hours, 1 unit when not
            if cat and not permissions._budget_ok(1):
                break
            rows += [dict(v, duration=v.get("duration")) for v in trending(cat)]
        rows += [{**v, "channel_id": v.get("channel_id") or str(v.get("channel_url", "")).rsplit("/", 1)[-1]}
                 for v in overview().get("outliers", [])]
    except Exception as e:  # noqa: BLE001
        log.info("creator discovery: free lists: %s", str(e)[:150])
    return rows


# ---------------------------------------------------------------- choosing creators
def known_creators(s=None) -> set:
    """Channel ids never to add again: in the inbox (any status), already a source, on the never-use list."""
    from . import permissions, strikes

    out = set(permissions._load())
    out |= set(strikes.blocked())
    own = s is None
    s = s or SessionLocal()
    try:
        for (url, q) in s.query(Channel.resolved_url, Channel.query).filter(Channel.kind == "channel"):
            for ref in (url or "", q or ""):
                m = re.search(r"(UC[\w-]{20,})", ref)
                if m:
                    out.add(m.group(1))
        for (cid,) in s.query(Destination.channel_id):
            if cid:
                out.add(cid)  # my own channels
    finally:
        if own:
            s.close()
    return out


def why_skip(n: dict, r: dict, known: set) -> str:
    """'' = this video's creator may be added; else the short reason."""
    from . import permissions, strikes, youtube

    cid = r.get("channel_id") or ""
    if not cid or not r.get("video_id"):
        return "no channel"
    if cid in known or strikes.is_blocked(cid):
        return "known"
    if r.get("cc"):
        return "creative commons"
    if youtube.RISKY.search(r.get("title") or "") or permissions.LABELS.search(r.get("channel") or ""):
        return "label or risky title"
    from .viral import LIVE_RE

    if LIVE_RE.search(r.get("title") or ""):
        return "stream"
    dur = r.get("duration")
    if dur is not None and dur < MIN_SECONDS:
        return "short"
    if int(r.get("views") or 0) < MIN_VIEWS:
        return "few views"
    if not on_topic(n, r.get("title") or "", r.get("tags")):
        return "off topic"
    return ""


def _best_per_creator(n: dict, rows: list[dict], known: set, skipped: dict) -> list[dict]:
    best: dict[str, dict] = {}
    for r in rows:
        why = why_skip(n, r, known)
        if why:
            skipped[why] = skipped.get(why, 0) + 1
            continue
        cur = best.get(r["channel_id"])
        if cur is None or int(r.get("views") or 0) > int(cur.get("views") or 0):
            best[r["channel_id"]] = r
    return list(best.values())


def _extra(n: dict, how: str, query: str = "") -> dict:
    return {"niche": n["label"][:80], "niche_key": n.get("key") or "", "dest_id": n["dest_id"], "found_by": how,
            "found_query": query[:80], "mail_about": n["about"]}


def _add(n: dict, picks: list[dict], how: str, limit: int, need_email: bool = False, status: dict | None = None) -> list[dict]:
    """Put the best creators in the inbox (public e-mail in the channel description first), each with a mail about
    their exact video. Returns the creators added."""
    from . import permissions

    if not picks or limit <= 0:
        return []
    picks = sorted(picks, key=lambda r: (_indian(r), int(r.get("views") or 0)), reverse=True)[:50]
    st = status if status is not None else {}
    emails = permissions.lookup_emails([r["channel_id"] for r in picks], force=need_email, status=st)  # 1 unit for 50 channels
    if need_email and st.get("failed"):
        return []  # could not look (budget / YouTube error): nobody is dropped for "no e-mail", the round tries again later
    picks.sort(key=lambda r: (bool(emails.get(r["channel_id"])), _indian(r), int(r.get("views") or 0)), reverse=True)
    known = set(permissions._load())
    added = []
    for r in picks:
        if len(added) >= limit:
            break
        if r["channel_id"] in known:
            continue
        if need_email and not emails.get(r["channel_id"]):
            continue  # nobody to write to: not added (the inbox fills with creators that can really be mailed)
        c = permissions.add_creator(r["channel_id"], r.get("channel") or "", r["video_id"], r.get("title") or "",
                                    int(r.get("views") or 0), emails.get(r["channel_id"]) or "",
                                    extra=_extra(n, how, r.get("query") or ""))
        known.add(r["channel_id"])
        added.append(c)
    return added


def _tell(n: dict, added: list[dict], how: str):
    if not added:
        return
    try:
        from .telegram import esc, notify

        notify(f"🤝 <b>{len(added)} new {esc(n['about'])} creator(s) in the permission inbox</b> ({esc(how)})\n" + "\n".join(
            f"• {esc(c.get('name') or '')}: {esc((c.get('video_title') or '')[:60])} — {int(c.get('views') or 0):,} views"
            + (" · e-mail found" if c.get("email") else "") for c in added[:25])
            + "\n\nMails go out under the inbox's own rules (Dashboard → Ideas → Permission inbox).")
    except Exception:  # noqa: BLE001
        pass


def discover(limit: int = DAILY, searches: int = SEARCHES_DAILY, how: str = "daily") -> dict:
    """One discovery round for this copy. limit = creators to add at most; searches = YouTube searches at most (each
    only when the budget allows). Returns {"added": [names], "searched": [...], "skipped": {...}, "note": ...}."""
    from . import permissions

    out = {"added": [], "searched": [], "skipped": {}, "note": "", "niche": None, "creators": []}
    n = niche_now()
    if not n:
        out["note"] = "no niche (or switched off): nothing to look for"
        return out
    out["niche"] = n["label"]
    known = known_creators()
    added: list[dict] = []
    lookup: dict = {}  # {"failed": True} when an e-mail lookup could not be made
    picks = _best_per_creator(n, _free_rows(), known, out["skipped"])
    added += _add(n, picks, how, limit, need_email=True, status=lookup)
    known |= {c["channel_id"] for c in added}
    v = _load()
    pos = int(v.get("qpos") or 0)
    tried = 0
    while len(added) < limit and tried < searches and n["queries"]:
        why = search_block()
        if why:
            out["note"] = why
            from . import quota

            quota.note_turn(False)
            break
        q = n["queries"][pos % len(n["queries"])]
        duration = "medium" if (pos // len(n["queries"])) % 2 == 0 else "long"
        pos += 1
        tried += 1
        try:
            ids = _search(q, duration)
        except Exception as e:  # noqa: BLE001
            permissions._yt_error(e, "searching creators of the channel's niche")
            out["note"] = "the YouTube search failed: " + str(e)[:120]
            break
        out["searched"].append(q)
        rows = [dict(r, query=q) for r in _videos([i for i in ids if i])]
        picks = _best_per_creator(n, rows, known, out["skipped"])
        new = _add(n, picks, how, limit - len(added), need_email=True, status=lookup)
        added += new
        known |= {c["channel_id"] for c in new}
    v = _load()
    v["qpos"] = pos
    _save(v)
    out["added"] = [c.get("name") or c["channel_id"] for c in added]
    out["creators"] = added
    _note_day(found=len(added), searches=len(out["searched"]), queries=out["searched"], note=out["note"], how=how,
              done=(bool(out["searched"]) and not lookup.get("failed")) or len(added) >= limit)
    if added:
        permissions.submit_once(permissions.email_round)  # their e-mail is looked up right away (not on the render worker)
        _tell(n, added, "found today" if how == "daily" else how)
    return out


def daily() -> list[dict]:
    """The inbox's daily round for a channel with a niche: up to 5 new on-topic creators a day (counted with every
    creator added today), one search. Returns the creators added (as refresh_inbox did)."""
    from . import permissions

    today = _today()
    have = sum(1 for c in permissions._load().values() if c.get("added") == today)
    if have >= DAILY:
        return []
    return discover(limit=DAILY - have, searches=SEARCHES_DAILY, how="daily")["creators"]


def discovery_due():
    """Every 2 hours (per account, inbox switched on): today's round once its search fits the budget — the quota day
    starts at 1:30 PM IST, when topic sources have not used the search budget yet."""
    from . import tenant

    if not niche_now():
        return None
    if tenant.current() == tenant.OWNER and not get_setting(ONCE_KEY):  # the one big round could not search yet
        return discovery_once()
    day = (_load().get("days") or {}).get(_today()) or {}
    if day.get("done"):
        return None
    return daily()


def discovery_once() -> dict | None:
    """The owner's copy, once after this release: one big round (up to 25 creators) so the inbox fills today."""
    from . import acl, tenant

    with tenant.use(tenant.OWNER):
        if get_setting(ONCE_KEY) or not acl.feature("permissions.manage") or not niche_now():
            return None
        res = discover(limit=BIG, searches=SEARCHES_BIG, how="first big round")
        if res["searched"] or res["added"]:  # nothing could be searched yet (budget): the 2-hourly round tries again
            set_setting(ONCE_KEY, json.dumps({"at": utcnow().isoformat() + "Z", "added": len(res["added"])}))
        return res


# ---------------------------------------------------------------- the Super Admin's own list
def _parse(text: str) -> list[str]:
    parts = [p.strip().strip("<>\"'") for p in re.split(r"[\n,;]+", text or "")]
    seen, out = set(), []
    for p in parts:
        if not p:
            continue
        k = p.lower().rstrip("/")
        if k not in seen:
            seen.add(k)
            out.append(p)
    return out


def _resolve(q: str) -> tuple[str, str]:
    """(channel id, name) of a channel link, @handle or UC id. Plain names cost a search: only when it fits."""
    from . import quota, youtube

    m = re.search(r"(UC[\w-]{22})", q)
    if m:
        return m.group(1), ""
    if not (re.search(r"youtube\.com/@", q) or q.startswith("@")):
        why = search_block()
        if why:
            raise ValueError("give the channel link or @handle (a name needs a YouTube search: " + why + ")")
    url, name = youtube.api_resolve_channel(q)
    quota.spend("read", 2)
    m = re.search(r"(UC[\w-]{20,})", url)
    if not m:
        raise ValueError("not found")
    return m.group(1), name


def _uploads(cid: str, depth: int) -> list[str]:
    from . import permissions, quota, youtube

    out, token = [], None
    while len(out) < depth:
        if not permissions._budget_ok(1):
            break
        r = youtube.client().playlistItems().list(part="contentDetails", playlistId="UU" + cid[2:],
                                                  maxResults=min(50, depth - len(out)), pageToken=token).execute()
        quota.spend("read")
        out += [x["contentDetails"]["videoId"] for x in r.get("items", []) if (x.get("contentDetails") or {}).get("videoId")]
        token = r.get("nextPageToken")
        if not token or not r.get("items"):
            break
    return out


def seed(text: str) -> dict:
    """The Super Admin pasted channel links / @handles of famous creators: each one (once) goes into the inbox with a
    mail about their most viewed video of the niche among their latest 50 (most viewed of all when none matches).
    Skipped: already in the inbox, a source, my own channel, on the never-use list, a label. Not limited to 5 a day
    (named by hand); mails still go out only under the inbox's rules."""
    from . import permissions, strikes, youtube

    items = _parse(text)
    if not items:
        raise ValueError("Paste channel links or @handles, one per line.")
    if len(items) > SEED_MAX:
        raise ValueError(f"At most {SEED_MAX} channels at a time.")
    n = niche(None) or {"label": "", "key": "", "dest_id": None, "about": "", "prof": None, "food": False}
    with SessionLocal() as s:
        if n["dest_id"] is None:
            d = main_destination(s)
            n["dest_id"] = d.id if d else None
        known = known_creators(s)
    out = {"added": [], "skipped": []}
    picks, ids = [], set()
    for q in items:
        try:
            cid, name = _resolve(q)
        except Exception as e:  # noqa: BLE001
            out["skipped"].append({"q": q[:120], "why": str(e)[:160]})
            continue
        if cid in ids:
            out["skipped"].append({"q": q[:120], "why": "twice in the list"})
            continue
        ids.add(cid)
        if cid in known or strikes.is_blocked(cid):
            out["skipped"].append({"q": q[:120], "why": "already in the inbox, a source, your own channel or never used"})
            continue
        try:
            rows = _videos(_uploads(cid, 50))
        except Exception as e:  # noqa: BLE001
            permissions._yt_error(e, "reading a creator's videos")
            out["skipped"].append({"q": q[:120], "why": "their videos could not be read now"})
            continue
        rows = [r for r in rows if r.get("channel_id") == cid and not r.get("cc") and (r.get("duration") or 0) >= MIN_SECONDS
                and not youtube.RISKY.search(r.get("title") or "")]
        if not rows:
            out["skipped"].append({"q": q[:120], "why": "no video to ask about (latest 50: none 90 s+ that is not CC)"})
            continue
        if permissions.LABELS.search(rows[0].get("channel") or name or ""):
            out["skipped"].append({"q": q[:120], "why": "music label / studio / TV"})
            continue
        good = [r for r in rows if n["prof"] and on_topic(n, r.get("title") or "", r.get("tags"))]
        best = max(good or rows, key=lambda r: int(r.get("views") or 0))
        best = dict(best, channel=best.get("channel") or name, topic=bool(good))
        picks.append(best)
    if picks:
        added = _add_seeded(n, picks)
        out["added"] = [c.get("name") or c["channel_id"] for c in added]
        _note_day(seeded=len(added), how="list")
        if added:
            permissions.submit_once(permissions.email_round)
            _tell(n if n.get("about") else dict(n, about="new"), added, "from your list")
    return out


def _add_seeded(n: dict, picks: list[dict]) -> list[dict]:
    from . import permissions

    emails = permissions.lookup_emails([r["channel_id"] for r in picks])
    added = []
    for r in picks:
        ex = _extra(n, "seed") if n.get("label") else {"found_by": "seed", "dest_id": n.get("dest_id")}
        c = permissions.add_creator(r["channel_id"], r.get("channel") or "", r["video_id"], r.get("title") or "",
                                    int(r.get("views") or 0), emails.get(r["channel_id"]) or "", extra=ex)
        added.append(c)
    return added


# ---------------------------------------------------------------- what the dashboard shows
def status() -> dict:
    from . import permissions

    n = niche_now()
    d = permissions._load()
    mine = [c for c in d.values() if c.get("found_by")]
    today = _today()
    v = _load()
    day = (v.get("days") or {}).get(today) or {}
    return {"on": enabled(), "niche": n["label"] if n else None, "channel": n["dest_name"] if n else None,
            "about": n["about"] if n else None, "found_today": sum(1 for c in mine if c.get("added") == today),
            "found": len(mine), "with_email": sum(1 for c in mine if c.get("email")),
            "mailed": sum(1 for c in mine if c.get("mailed")),
            "mailed_today": sum(1 for c in mine if c.get("mailed") and str(c.get("asked_at") or "").startswith(today)),
            "replied": sum(1 for c in mine if c.get("reply_id") or c.get("status") in ("replied", "granted", "declined")),
            "yes": sum(1 for c in mine if c.get("status") == "granted"),
            "no": sum(1 for c in mine if c.get("status") == "declined"),
            "sources": sum(1 for c in mine if c.get("source_id")),
            "searches_today": int(day.get("searches") or 0), "queries_today": day.get("queries") or [],
            "note": day.get("note") or "", "last": v.get("last"), "once": bool(get_setting(ONCE_KEY)),
            "per_day": DAILY, "big": BIG}


# ---------------------------------------------------------------- permission sources: most viewed first
def popular_video_ids(channel_url: str, seen: set, n: int, dest_id: int | None) -> list[str] | None:
    """For a source with pick "popular": the creator's latest POPULAR_DEPTH uploads ranked by views (a little less
    for old ones: views / (1 + age in years)), real videos only (more than 60 s), on topic for the channel's niche
    when it has one, never one already used. None = could not be read (the source lists newest first instead)."""
    from datetime import datetime

    from . import permissions

    m = re.search(r"/channel/(UC[\w-]{20,})", channel_url or "")
    if not m or not permissions._budget_ok(3):
        return None
    try:
        ids = [i for i in _uploads(m.group(1), POPULAR_DEPTH) if i not in seen]
        rows = _videos(ids) if ids else []
    except Exception as e:  # noqa: BLE001
        permissions._yt_error(e, "ranking a creator's most viewed videos")
        return None
    if ids and not rows:
        return None
    nn = None
    if dest_id:
        try:
            with SessionLocal() as s:
                from . import niche_guard

                prof = niche_guard.profile(s, dest_id)
            if prof and prof.get("niche") is not False:
                low = prof["label"].lower()
                nn = {"prof": prof, "food": "food" in low or "khana" in low}
        except Exception:  # noqa: BLE001
            nn = None
    now = utcnow()

    def score(r):
        try:
            age = (now - datetime.fromisoformat(str(r.get("published") or "").replace("Z", ""))).days
        except ValueError:
            age = 365
        return int(r.get("views") or 0) / (1 + max(0, age) / 365)
    keep = [r for r in rows if (r.get("duration") or 0) > 60 and r.get("video_id") not in seen
            and (nn is None or on_topic(nn, r.get("title") or "", r.get("tags")))]
    keep.sort(key=score, reverse=True)
    return [r["video_id"] for r in keep][: max(1, n)]
