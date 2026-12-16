"""One topic per channel (switch "niche.guard"): clips that are clearly off the channel's niche are parked, not posted.

A YouTube channel (Destination) HAS a niche when
  * one of its active sources was made by "What is your channel about?" (Channel.niche = a ready-made niche key from
    app/niches.py, or custom:<typed topic>), or
  * the Super Admin wrote its niche words (POST /api/admin/niche-guard {"dest_id", "words"}; setting niche_words).
A channel without a niche is never touched — except for its BLOCKED words (below).

Blocked words ("Never post videos about", 30 Nov 2026: the owner blocked beef on the food channel): the Super Admin
writes them per channel next to the niche words, separated by commas (same address, field "blocked"; setting
niche_blocked). A phrase of several words counts as a phrase ("red meat" does not block "red"); words are matched
whole and as written, only a plural s is let through (beef = beefs; "news" never becomes "new"). A source video whose
title or one of its first 12 tags contains one of them is off topic, whatever else is true: a creator typical for the channel, a
matching niche word, a video with too few tags to judge, a channel without a niche. Only my own videos stay exempt.
Everything after that is the same as for any off-topic clip (parked, never deleted; new videos skipped).

On-topic words = the niche's label, its search phrases, a few plain words of the same subject (EXTRA), the words the
Super Admin wrote, and the channel's typical sources: the search words of its active topic / trending sources, and
creators of whom 3 or more clips already went up on this channel, most of them on topic.

A waiting clip (queued / waiting for the helper / ready for review — never one already on YouTube, never one being
rendered right now, never my own reels or my own videos, never a hand-edited one) is off topic only when its source
video's title and tags share NO topic word with all that (conservative: one shared word keeps it).

Off-topic clips are PARKED (status "draft", error "Parked: off topic for <channel> ..."), never deleted. The daily
un-parking (autopilot.unpark_due) leaves them parked while the guard is on. When parking would take more than
MAX_SHARE of a channel's waiting clips, nothing is parked for that channel: the owner gets one message a day instead.
New videos: autopilot._process_video skips an off-topic video before it becomes a clip (off_topic_video).
"""
import json
import logging
import re
from datetime import timedelta

from sqlalchemy import update

from . import keywords as kw
from .db import Channel, Clip, Destination, Project, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)

MAX_SHARE = 0.4  # never park more than this share of a channel's waiting clips in one go (report instead)
WAITING = ("queued", "fetching", "rendering", "rendered")  # the channel's waiting line (for the share)
PARKABLE = ("queued", "fetching", "rendered")  # "rendering" is in flight: looked at again next round
TYPICAL_MIN = 3  # uploaded clips of one creator on this channel before the creator counts as a typical source
PARK_NOTE = "Parked: off topic for {dest} (its niche: {niche}). {why} Nothing is deleted: press Render to use it anyway."
WORDS_KEY = "niche_words"  # {dest_id: "words the Super Admin wrote"}
BLOCKED_MARK = "(blocked word)"  # how a reason / parking note says it was a blocked word, not the niche
BLOCKED_KEY = "niche_blocked"  # {dest_id: "words the channel never posts about"} (per copy, like the niche words)
TOLD_KEY = "niche_guard_told"  # {dest_id: "YYYY-MM-DD"} the owner was told today that too much would be parked
LAST_KEY = "niche_guard_last"  # the last round's summary (shown on My channels)

# words that say nothing about a subject (they appear in the ready-made phrases of every niche)
GENERIC = set("""india indian hindi english desi vlog vlogs video videos tutorial tutorials explained explain beginner
    beginners tip tips review reviews best top famous new latest how what life lesson lessons basic basics routine short
    shorts moment moments full official viral trending part episode day today world""".split())
# plain words of the same subject, so "Best Biryani in Hyderabad" is food even though no ready-made phrase says biryani
EXTRA = {
    "food": """food foods street recipe recipes cook cooking cooked kitchen chef eat eating ate taste tasting tasty spicy
        restaurant dhaba thali biryani pizza burger momos momo chaat samosa dosa idli paneer chicken mutton tikka kebab
        paratha roti curry dal sweet sweets mithai dessert cake snack snacks breakfast lunch dinner khana khane nashta
        vada pav pani puri golgappa noodles maggi chai tea coffee juice lassi butter fry fried bbq grill
        chole bhature jalebi gulab jamun kulcha kachori sabzi litti chokha haleem rabri falooda sandwich gol gappe
        gappa egg omelette anda aloo tikki pakora pakode bhaji pav bhaji halwa kheer ladoo laddu barfi rasgulla
        rasmalai kulfi ice cream shake rolls roll kathi shawarma tandoori naan kulche rajma chawal rice pulao khichdi
        upma poha uttapam vadapav misal bhel sev puri dahi papdi lassi thandai sharbat nihari kebabs korma rogan josh
        fish prawn seafood keema handi kadai makhani masala dabeli pakoras chaap soya halwai mithaiwala vendor wala
        छोले भटूरे आलू टिक्की चाट समोसा जलेबी पकोड़े बिरयानी मोमोज़ मोमोज पानीपुरी गोलगप्पे खाना स्वाद मिठाई चाय पराठा डोसा
        नाश्ता कुल्फी लस्सी पनीर चिकन मटन""",
    "tech": """tech technology gadget gadgets phone phones smartphone mobile laptop computer pc unboxing iphone android
        samsung apple camera earbuds headphones watch smartwatch charger app apps ai software hardware""",
    "devops": """devops cloud aws azure gcp kubernetes docker linux programming coding code developer software python
        java javascript terraform ci cd pipeline server""",
    "comedy": """comedy funny fun prank joke jokes laugh laughing standup stand-up sketch meme memes roast hilarious""",
    "motivation": """motivation motivational inspiration inspiring success study discipline mindset speech goals dream
        dreams hustle""",
    "travel": """travel trip tour journey road mountains beach hill hills himachal goa manali kashmir kerala ladakh trek
        trekking adventure explore temple city village""",
    "fitness": """fitness workout gym exercise yoga weight loss muscle cardio abs diet protein running health healthy""",
    "cars": """car cars bike bikes motorcycle ride riding drive driving suv engine royal enfield scooter auto
        automobile racing""",
    "gaming": """game games gaming gameplay gamer minecraft gta pubg bgmi freefire fortnite valorant roblox console
        playstation xbox""",
    "education": """facts fact science knowledge gk general amazing learn learning history space physics chemistry
        biology study""",
    "finance": """finance money invest investing investment stock stocks share market mutual fund funds saving savings
        budget tax income rich""",
    "beauty": """beauty makeup skincare skin hair hairstyle fashion outfit saree style styling look lipstick""",
}


def enabled() -> bool:
    from .hooks import on

    return on("niche.guard")


def _stems(text: str) -> set:
    return {w for w in kw.topic_stems(text or "") if w not in GENERIC and len(w) > 1}


def _admin_words() -> dict:
    try:
        v = json.loads(get_setting(WORDS_KEY) or "{}")
    except (TypeError, ValueError):
        v = {}
    return {str(k): str(x) for k, x in v.items()} if isinstance(v, dict) else {}


def set_words(dest_id: int, words: str) -> dict:
    d = _admin_words()
    words = " ".join(str(words or "").split())[:2000]
    if words:
        d[str(int(dest_id))] = words
    else:
        d.pop(str(int(dest_id)), None)
    set_setting(WORDS_KEY, json.dumps(d, ensure_ascii=False))
    return d


def _blocked_words() -> dict:
    try:
        v = json.loads(get_setting(BLOCKED_KEY) or "{}")
    except (TypeError, ValueError):
        v = {}
    return {str(k): str(x) for k, x in v.items()} if isinstance(v, dict) else {}


def get_blocked(dest_id: int) -> str:
    """The words this channel never posts about, as the Super Admin wrote them ('' = none)."""
    return _blocked_words().get(str(int(dest_id)), "")


def _phrases(words) -> list:
    """The blocked phrases as typed, one per comma / semicolon / line: [(its words, as typed)]. A phrase of several
    words is ONE entry ("red meat" does not block "red")."""
    import re

    out = []
    for part in re.split(r"[,;\n]+", str(words or "")):
        toks = kw.tokens(part)
        if toks and (len(toks) > 1 or len(toks[0]) > 1 or kw.DEVA.search(toks[0])):
            out.append((toks, " ".join(part.split())))
    return out


def set_blocked(dest_id: int, words: str) -> dict:
    """Save (or with '' remove) the blocked words / phrases of one channel, separated by commas."""
    d = _blocked_words()
    words = ", ".join(dict.fromkeys(typed for _toks, typed in _phrases(words)))[:2000]
    if words:
        d[str(int(dest_id))] = words
    else:
        d.pop(str(int(dest_id)), None)
    set_setting(BLOCKED_KEY, json.dumps(d, ensure_ascii=False))
    return d


def _blocked_stems(words: str) -> dict:
    """{the phrase's words, lower case, joined by one space: the phrase as written}. The words are NOT stemmed
    ("news" stays "news"); blocked_hit lets only a plural s on the last word through."""
    return {" ".join(toks): typed for toks, typed in _phrases(words)}


def _same(tok: str, word: str) -> bool:
    return tok == word or (word.isascii() and tok == word + "s")  # beef = beefs; nothing else is folded


def blocked_hit(prof: dict | None, title, tags) -> str:
    """The blocked word or phrase (as the Super Admin wrote it) found in the video's title or one of its first 12
    tags (what the niche check itself reads: _video_stems), '' = none. Whole words, in the typed order, inside ONE
    title / tag."""
    blocked = (prof or {}).get("blocked") or {}
    if not blocked:
        return ""
    texts = [kw.tokens(title)] + [kw.tokens(x) for x in list(tags or [])[:12]]
    for key, typed in blocked.items():
        ph = key.split(" ")
        n = len(ph)
        for toks in texts:
            for i in range(len(toks) - n + 1):
                if all(toks[i + j] == ph[j] for j in range(n - 1)) and _same(toks[i + n - 1], ph[-1]):
                    return typed
    return ""


INDIAN_WORDS = set("""indian india desi bharat hindi mumbai delhi kolkata chennai hyderabad bangalore bengaluru lucknow punjab
    punjabi gujarat gujarati rajasthan rajasthani bengali bengal kerala tamil telugu kashmir amritsar jaipur varanasi surat
    ahmedabad pune nagpur indore bhopal patna odisha bihar assam goa maharashtra south north biryani momos momo chaat samosa
    dosa idli paneer tikka paratha parantha roti curry dal dhaba thali mithai vada pav bhaji puri golgappa gol gappa chole
    bhature jalebi gulab jamun kulcha kachori sabzi litti chokha haleem rabri falooda tandoori naan rajma pulao khichdi upma
    poha uttapam misal bhel sev dahi papdi lassi thandai nihari korma rogan josh kheer ladoo laddu barfi rasgulla rasmalai
    kulfi halwa masala makhani kadai keema handi malpua bhurji vorta omelet chaap kathi roll rolls pakora pakoda pakode aloo
    tikki chai sharbat sambar sambhar vadapav khaman dhokla thepla poli bonda murukku ghee tadka dum lallan bhatura chowmein
    maggi appe paniyaram himachal himachali uttarakhand pahadi bombay agra raipur gurgaon noida""".split())
# Hindi written in Latin letters ("Himachal Ki Traditional Dish", "Snowfall hua aur banaaye ...") is an Indian video too
HINGLISH = set("""ki ka ke hai hain mein aur nahi bhi wala wali wale kaise kya pehle banaye banaaye banaya khushboo hua hui""".split())
# a place says where, not that it is about food ("Delhi to Vietnam flight"); these words alone are often something else
# ("Steph Curry", "she COOKS him", "rolls")
PLACES = """delhi mumbai bombay kolkata chennai hyderabad bangalore bengaluru lucknow punjab gujarat rajasthan bengal kerala
    kashmir amritsar jaipur varanasi surat ahmedabad pune nagpur indore bhopal patna odisha bihar assam goa maharashtra agra
    raipur gurgaon noida himachal uttarakhand south north dubai vietnam kannada tamil telugu bharat"""
UNSURE = "curry cook roll rolls"
_DEVA = re.compile(r"[ऀ-ॿ]")


def indian_ok(title, tags) -> bool:
    """A channel for INDIAN food: the source video says so — Hindi script, India / an Indian city or state, or an Indian
    dish word. "Dubai kebabs", "McDonald's burgers" and "Iran street food" share the word food but are not it."""
    text = " ".join([str(title or "")] + [str(t) for t in list(tags or [])[:12]])
    if _DEVA.search(text):
        return True
    return bool(set(re.findall(r"[a-z]+", text.lower())) & (INDIAN_WORDS | HINGLISH))


def profile(s, dest_id: int) -> dict | None:
    """The niche of one channel: {"label", "stems", "typical": creators, "blocked": {stem: word}, "niche": bool} —
    None when it has no niche and no blocked words. "niche" False = only the blocked words are checked."""
    from . import niches

    blocked = _blocked_stems(_blocked_words().get(str(dest_id)))
    labels, text = [], []
    for ch in s.query(Channel).filter(Channel.destination_id == dest_id, Channel.niche.isnot(None),
                                      Channel.niche != "", Channel.auto.is_(True)):
        key = ch.niche or ""
        if key in niches.BY_KEY:
            n = niches.BY_KEY[key]
            labels.append(n["label"])
            text += [n["label"]] + list(n["phrases"]) + [EXTRA.get(key, "")]
        elif key.startswith("custom:"):
            t = key.split(":", 1)[1].replace("-", " ")
            labels.append(t)
            text.append(t)
        text.append(ch.query or "")
    typed = _admin_words().get(str(dest_id))
    if typed:
        labels.append(typed)
        text.append(typed)
        low = typed.lower()
        text += [v for k, v in EXTRA.items() if k in low]  # "food" typed -> the whole food word list (dishes, Hindi)
    if not labels:  # no niche: nothing is judged by topic, only the blocked words (if any)
        return {"label": "", "stems": set(), "typical": set(), "blocked": blocked, "niche": False} if blocked else None
    stems = set()
    for t in text:
        stems |= _stems(t)
    # the channel's typical sources: its own topic searches, and creators already on it with on-topic clips
    for ch in s.query(Channel).filter(Channel.destination_id == dest_id, Channel.auto.is_(True),
                                      Channel.kind.in_(["topic", "trending"])):
        if ch.query and not str(ch.query).isdigit():
            stems |= _stems(ch.query)
    seen: dict[str, list[int]] = {}
    rows = (s.query(Project.channel_url, Project.title, Project.tags).join(Clip, Clip.project_id == Project.id)
            .filter(Clip.destination_id == dest_id, Clip.status == "uploaded", Project.channel_url.isnot(None)).all())
    for url, title, tags in rows:
        on = bool(_video_stems(title, tags) & stems)
        n = seen.setdefault(url, [0, 0])
        n[0] += 1
        n[1] += int(on)
    typical = {u for u, (n, good) in seen.items() if n >= TYPICAL_MIN and good * 2 >= n}
    # words the Super Admin typed are the rule: a creator who sometimes posts on topic does not bring the rest along
    indian = bool(re.search(r"\bindian?\b|\bdesi\b", (typed or "") + " " + " ".join(labels), re.I)) and "food" in (
        (typed or "") + " ".join(labels)).lower()  # a channel for Indian FOOD: the source must be Indian food too
    return {"label": ", ".join(dict.fromkeys(labels))[:120], "stems": stems, "typical": set() if typed else typical,
            "blocked": blocked, "indian": indian, "niche": True}


def _video_stems(title, tags) -> set:
    return _stems(" ".join([str(title or "")] + [str(t) for t in list(tags or [])[:12]]))


def why_off(prof: dict | None, title: str, tags, creator_url: str | None = None, mode: str | None = None) -> str:
    """'' = on topic (or no niche, or my own video). Else the plain reason it is off topic."""
    if not prof or mode in ("original", "own"):
        return ""
    bad = blocked_hit(prof, title, tags)
    if bad:  # wins over everything below: a typical creator, a niche word, too little to judge by
        return ("Its source video (“" + str(title or "")[:70] + "”) is about “" + bad + "”, which this channel never posts "
                + BLOCKED_MARK + ".")
    if mode in ("film", "compilation"):
        return ""  # a story film / long video: made from material already checked (films check blocked words themselves)
    if prof.get("niche") is False:
        return ""  # a channel without a niche: only its blocked words are checked
    if creator_url and creator_url in prof["typical"]:
        return ""
    words = _video_stems(title, tags)
    if not words:
        return ""  # nothing to judge by: keep it
    hits = words & prof["stems"]
    if prof.get("indian"):  # Indian food: a place or one unsure word alone does not make it about food
        hits -= _stems(PLACES)
        if len(hits) == 1 and hits <= _stems(UNSURE):
            hits = set()
    if hits:
        if prof.get("indian") and mode != "permission" and not indian_ok(title, tags):  # (a creator who said yes: kept)
            return "Its source video (“" + str(title or "")[:70] + "”) is food, but not Indian food (this channel is Indian food)."
        return ""
    return "Its source video (“" + str(title or "")[:70] + "”) shares no topic word with the channel's niche."


def off_topic_video(s, dest_id: int | None, info: dict, mode: str | None = None) -> str:
    """For autopilot: a new video about to become a clip for this channel. '' = fine / guard off / no niche."""
    if not dest_id or not enabled():
        return ""
    try:
        prof = profile(s, dest_id)
        if prof and mode not in ("original", "own") and blocked_hit(prof, info.get("title"), info.get("tags")):
            return why_off(prof, info.get("title"), info.get("tags"), info.get("channel_url"), mode)  # the title alone is enough
        if len([t for t in (info.get("tags") or []) if str(t).strip()]) < 3:
            return ""  # a skipped video is never tried again: only judge one whose tags say what it is about
        return why_off(prof, info.get("title"), info.get("tags"), info.get("channel_url"), mode)
    except Exception:  # noqa: BLE001  (the guard never stops a source by failing)
        log.exception("niche guard: video check")
        return ""


def still_off(s, c: Clip, cache: dict | None = None) -> bool:
    """For the daily un-parking: is this parked clip still off topic (and the guard on)?"""
    if not enabled() or not (c.error or "").startswith("Parked: off topic"):
        return False
    cache = {} if cache is None else cache
    if c.destination_id not in cache:
        cache[c.destination_id] = profile(s, c.destination_id) if c.destination_id else None
    p = s.get(Project, c.project_id)
    return bool(p and why_off(cache[c.destination_id], p.title, p.tags, p.channel_url, p.mode))


def _hands_off(c: Clip, p: Project | None) -> bool:
    """Edited by hand, or parked once and brought back by the owner: his choice stays."""
    from .pcfolder import source_made

    if (c.kw or {}).get("niche_parked"):
        return True
    return bool(c.meta_edited) and not source_made(c, p)


def preview(s=None, force: bool = False) -> dict:
    """What the guard would do now, per channel, without changing anything."""
    own = s is None
    s = s or SessionLocal()
    try:
        out = []
        for d in s.query(Destination).order_by(Destination.id):
            prof = profile(s, d.id)
            line = s.query(Clip).filter(Clip.destination_id == d.id, Clip.status.in_(WAITING), Clip.youtube_id.is_(None)).all()
            row = {"dest_id": d.id, "channel": d.name, "niche": (prof["label"] or None) if prof else None, "waiting": len(line),
                   "off": [], "action": "no niche: nothing is checked", "words": _admin_words().get(str(d.id), ""),
                   "blocked": get_blocked(d.id)}
            if prof:
                for c in line:
                    p = s.get(Project, c.project_id)
                    if c.status not in PARKABLE or (not force and _hands_off(c, p)):
                        continue
                    why = why_off(prof, p.title, p.tags, p.channel_url, p.mode) if p else ""
                    if why:
                        row["off"].append({"clip_id": c.id, "title": c.title, "source": p.title, "creator": p.channel,
                                           "status": c.status, "publish_at": c.publish_at.isoformat() + "Z" if c.publish_at else None,
                                           "why": why, "pc": bool(c.pc_item_id)})
                share = len(row["off"]) / max(1, len(line))
                row["share"] = round(share, 2)
                row["blocked_off"] = sum(1 for o in row["off"] if BLOCKED_MARK in o["why"])  # about a blocked word
                if not row["off"]:
                    row["action"] = "all on topic"
                elif share > MAX_SHARE and not force:
                    # never silent: the 40 % stop also holds back clips about a BLOCKED word — say how many
                    row["action"] = (f"too many ({len(row['off'])} of {len(line)} waiting clips"
                                     + (f", {row['blocked_off']} of them about a blocked word" if row["blocked_off"] else "")
                                     + "): NOTHING is parked, the owner is told — check the channel's niche"
                                     + (" and its blocked words; those clips still go out until this is settled"
                                        if row["blocked_off"] else ""))
                else:
                    row["action"] = f"park {len(row['off'])} of {len(line)}"
                row["refused"] = bool(row["off"]) and share > MAX_SHARE and not force
            out.append(row)
        return {"on": enabled(), "max_share": MAX_SHARE, "channels": out}
    finally:
        if own:
            s.close()


def _tell(dest_name: str, n: int, total: int, did: int, blocked: int = 0):
    """One message a day per channel: parking would empty too much of the line."""
    day = utcnow().strftime("%Y-%m-%d")
    try:
        told = json.loads(get_setting(TOLD_KEY) or "{}")
    except (TypeError, ValueError):
        told = {}
    if told.get(str(did)) == day:
        return False
    told[str(did)] = day
    set_setting(TOLD_KEY, json.dumps(told))
    text = (f"Channel “{dest_name}”: {n} of its {total} waiting clips look off topic for its niche. That is more than "
            f"{int(MAX_SHARE * 100)}%, so nothing was parked. Please check the channel's niche (Sources → What is your "
            "channel about?) or the list in the Super Admin's niche check.")
    if blocked:
        text += (f" {blocked} of them are about a word this channel never posts (blocked word): they were NOT parked "
                 "either and still go out until this is settled.")
    try:
        from . import phone

        phone._say(text, title="Raji Studio: off-topic clips", tags="warning", mail=True)
    except Exception as e:  # noqa: BLE001
        log.warning("niche guard message: %s", str(e)[:150])
    try:
        from . import acl

        acl.record_here("niche.guard", text[:480])
    except Exception:  # noqa: BLE001
        pass
    return True


def apply(force: bool = False) -> dict:
    """Park the off-topic waiting clips of every channel with a niche (never more than MAX_SHARE of a channel's line)."""
    from .autopilot import SLOT_LOCK

    res = {"parked": 0, "refused": [], "channels": 0}
    if not enabled():
        res["off"] = True
        return res
    with SLOT_LOCK, SessionLocal() as s:
        view = preview(s, force)
        for row in view["channels"]:
            if not row["off"]:
                continue
            res["channels"] += 1
            if row.get("refused"):
                res["refused"].append({"dest_id": row["dest_id"], "off": len(row["off"]), "waiting": row["waiting"],
                                       "blocked": row.get("blocked_off", 0), "why": row["action"]})
                _tell(row["channel"] or "", len(row["off"]), row["waiting"], row["dest_id"], row.get("blocked_off", 0))
                continue
            for o in row["off"]:
                note = PARK_NOTE.format(dest=row["channel"] or "this channel", niche=row["niche"] or "not set",
                                        why=o["why"])[:1000]
                c = s.get(Clip, o["clip_id"])
                mark = dict((c.kw if c is not None else None) or {})
                mark["niche_parked"] = utcnow().isoformat() + "Z"  # parked once: if the owner uses it anyway, it stays
                cond = [Clip.id == o["clip_id"], Clip.status == o["status"], Clip.youtube_id.is_(None)]
                if o["pc"]:
                    note = note.replace("press Render to use it anyway", "Clips → From my PC → Show again, then Approve, uses it anyway")
                if not force and not o["pc"]:
                    cond.append(Clip.meta_edited.isnot(True))
                done = s.execute(update(Clip).where(*cond)
                                 .values(status="draft", autoqueue=False, job_lease=None, fetch_since=None,
                                         publish_at=None, error=note, kw=mark))
                if done.rowcount:
                    res["parked"] += 1
                    if o["pc"]:
                        from .pcfolder import set_aside

                        s.refresh(c)
                        set_aside(s, c, note)
                    log.info("niche guard: parked clip %s (%s)", o["clip_id"], o["source"])
            s.commit()
    if res["parked"]:
        try:
            from . import acl

            acl.record_here("niche.guard", f"Parked {res['parked']} off-topic clip(s) (nothing deleted)")
        except Exception:  # noqa: BLE001
            pass
    set_setting(LAST_KEY, json.dumps({"at": utcnow().isoformat() + "Z", "parked": res["parked"],
                                      "refused": len(res["refused"]),  # channels where the 40 % stop held everything back
                                      "refused_off": sum(r["off"] for r in res["refused"]),
                                      "refused_blocked": sum(r.get("blocked", 0) for r in res["refused"])}))
    return res


HIDDEN_NOTE = "Kept private: off topic for this channel's niche (not deleted; it stays on YouTube as private)."


def hide_uploaded(limit: int = 12) -> dict:
    """Videos already on YouTube with a future publish time whose source is off topic: set to private with no publish
    time (youtube.keep_private, ~51 units each; nothing is deleted), so the channel shows one topic. Only while the
    day's budget still covers every waiting upload. The freed days are filled by the re-spacing."""
    from datetime import timedelta

    from . import quota, youtube
    from .comments import _uploads_due_here
    from .db import utcnow

    out = {"hidden": 0, "left": 0, "stopped": ""}
    if not enabled():
        return out
    now = utcnow()
    with SessionLocal() as s:
        rows = s.query(Clip).filter(Clip.status == "uploaded", Clip.youtube_id.isnot(None), Clip.kept_private.isnot(True),
                                    Clip.removed_at.is_(None), Clip.publish_at.isnot(None),
                                    Clip.publish_at > now + timedelta(hours=1)).order_by(Clip.publish_at).all()
        cache, todo = {}, []
        for c in rows:
            if c.destination_id not in cache:
                cache[c.destination_id] = profile(s, c.destination_id) if c.destination_id else None
            p = s.get(Project, c.project_id)
            if p is not None and why_off(cache[c.destination_id], p.title, p.tags, p.channel_url, p.mode):
                todo.append((c.id, c.destination_id, c.youtube_id))
    out["left"] = len(todo)
    bad = set()
    for cid, did, vid in todo[:limit]:
        if did in bad:
            continue
        if not quota.can_update(_uploads_due_here()) or not quota.shared_room(quota.COST["update"] + quota.COST["read"]):
            out["stopped"] = "today's YouTube budget is kept for uploads"
            break
        try:
            youtube.keep_private(did, vid)
        except LookupError:
            pass  # gone from YouTube: it cannot go public either
        except youtube.NeedsReconnect:
            bad.add(did)
            continue
        except Exception as e:  # noqa: BLE001
            m = str(e)
            log.warning("niche guard: could not keep video %s private: %s", vid, m[:200])
            if "quotaExceeded" in m or "dailyLimitExceeded" in m:
                quota.exhaust()
                out["stopped"] = "YouTube's daily budget is used up"
                break
            continue
        with SessionLocal() as s:
            c = s.get(Clip, cid)
            if c is not None:
                c.kept_private, c.live_noted, c.error = True, True, HIDDEN_NOTE
                if c.comment_id is None:
                    c.comment_state = "off"  # a private video gets no first comment
                s.commit()
        out["hidden"] += 1
        out["left"] -= 1
        try:
            from . import acl

            acl.record_here("niche.guard", f"Kept private (off topic): clip #{cid} — video {vid} stays on YouTube as private")
        except Exception:  # noqa: BLE001
            pass
    if out["hidden"]:
        try:
            from . import tuneups

            out["respaced"] = tuneups.respace_waiting()  # the freed days get waiting clips
        except Exception:  # noqa: BLE001
            log.exception("niche guard: re-spacing after keeping videos private")
    return out


PURGE_LIFE = timedelta(days=3)
PURGE_KEY = "purge_offtopic"  # the owner asked (26-27 Nov 2026) to delete every off-topic video: runs until done


def purge(limit: int = 20, dry: bool = False, also: list | None = None, also_public: bool = False) -> dict:
    """The owner's explicit request: delete what is off topic for the channel's niche.
    * dashboard: clips parked as off topic (never uploaded) — row and files deleted;
    * YouTube: off-topic videos of the channel that are still PRIVATE (scheduled, never public) — deleted on YouTube
      (youtube.delete_private_video refuses anything public), then the clip row is marked removed.
    Public videos are never touched. Within the day's YouTube budget (uploads first); the rest the next run."""
    import shutil

    from . import quota, youtube
    from .comments import _uploads_due_here
    from .config import DATA_DIR
    from .db import utcnow

    out = {"dashboard": 0, "youtube": 0, "left_youtube": 0, "kept": [], "stopped": "", "dry": dry}
    with SessionLocal() as s:
        # (a clip parked for a BLOCKED word is never deleted by this: the owner asked to delete off-niche clips, long
        # before blocked words existed; blocked ones stay parked)
        parked = [c.id for c in s.query(Clip).filter(Clip.status == "draft", Clip.youtube_id.is_(None),
                                                     Clip.error.like("Parked: off topic%"))
                  if BLOCKED_MARK not in (c.error or "")]
        cache, yt = {}, []
        for c in s.query(Clip).filter(Clip.youtube_id.isnot(None), Clip.removed_at.is_(None),
                                      Clip.status == "uploaded"):
            if c.destination_id not in cache:
                cache[c.destination_id] = profile(s, c.destination_id) if c.destination_id else None
            p = s.get(Project, c.project_id)
            why = why_off(cache[c.destination_id], p.title, p.tags, p.channel_url, p.mode) if p is not None else ""
            if c.id in set(also or []) or (why and BLOCKED_MARK not in why):  # blocked-word videos: kept private, not deleted
                if c.publish_at is None or c.publish_at > utcnow() or c.kept_private or (also_public and c.id in set(also or [])):
                    yt.append((c.id, c.destination_id, c.youtube_id, c.title or ""))
    out["left_youtube"] = len(yt)
    if dry:
        out["dashboard"], out["youtube"] = len(parked), len(yt)
        out["titles"] = [t[:60] for *_x, t in yt]
        return out
    with SessionLocal() as s:
        for cid in parked:
            c = s.get(Clip, cid)
            if c is not None and c.youtube_id is None and c.status == "draft":
                shutil.rmtree(DATA_DIR / "clips" / str(cid), ignore_errors=True)
                s.delete(c)
                out["dashboard"] += 1
        s.commit()
    bad = set()
    for cid, did, vid, title in yt[:limit]:
        if did in bad:
            continue
        if not quota.can_update(_uploads_due_here()) or not quota.shared_room(quota.COST["update"] + quota.COST["read"]):
            out["stopped"] = "today's YouTube budget is kept for uploads"
            break
        with SessionLocal() as s:  # marked first, so the deletion watcher never takes it for a YouTube removal
            c = s.get(Clip, cid)
            before = (c.yt_state, c.removed_at) if c is not None else (None, None)
            if c is not None:
                c.yt_state, c.removed_at = "deleted:owner", utcnow()
                s.commit()

        def _undo():
            with SessionLocal() as s2:
                c2 = s2.get(Clip, cid)
                if c2 is not None:
                    c2.yt_state, c2.removed_at = before
                    s2.commit()
        try:
            res = youtube.delete_private_video(did, vid, any_privacy=also_public and cid in set(also or []))
        except youtube.NeedsReconnect:
            _undo()
            bad.add(did)
            continue
        except Exception as e:  # noqa: BLE001
            m = str(e)
            _undo()
            log.warning("purge: could not delete %s: %s", vid, m[:200])
            if "quotaExceeded" in m or "dailyLimitExceeded" in m:
                quota.exhaust()
                out["stopped"] = "YouTube's daily budget is used up"
                break
            continue
        if res.startswith("kept:"):
            _undo()
            out["kept"].append(vid)  # public / unlisted: never deleted by this
            continue
        with SessionLocal() as s:
            c = s.get(Clip, cid)
            if c is not None:
                c.removed_at, c.yt_state, c.kept_private = utcnow(), "deleted:owner", True
                c.error = "Deleted from YouTube on the owner's request: off topic for this channel."
                s.commit()
        out["youtube"] += 1
        out["left_youtube"] -= 1
        try:
            from . import acl

            acl.record_here("niche.guard", f"Deleted off-topic private video {vid} (clip #{cid}: {title[:60]})")
        except Exception:  # noqa: BLE001
            pass
    if out["youtube"]:
        try:
            from . import tuneups

            out["respaced"] = tuneups.respace_waiting()  # their days get food clips
        except Exception:  # noqa: BLE001
            log.exception("purge: re-spacing")
    if not out["left_youtube"] and not out["stopped"]:
        set_setting(PURGE_KEY, "")
    return out


def guard_due() -> dict:
    """Timed job (switch "niche.guard", every 6 hours per account)."""
    out = apply()
    try:
        out = dict(out or {})
        raw = get_setting(PURGE_KEY)
        if raw:
            try:
                req = json.loads(raw)
                req = req if isinstance(req, dict) else {}
            except (TypeError, ValueError):
                req = {}
            if str(req.get("at") or "") < (utcnow() - PURGE_LIFE).isoformat():  # an old order: what is parked today was not
                set_setting(PURGE_KEY, "")  # meant by it ("Nothing is deleted" stands on every parked clip)
            else:
                out["purge"] = purge(also=req.get("also") or [], also_public=bool(req.get("public")))  # until all gone
        out["private"] = hide_uploaded()
    except Exception:  # noqa: BLE001
        log.exception("niche guard: keeping off-topic videos private")
    return out


def last() -> dict:
    try:
        v = json.loads(get_setting(LAST_KEY) or "{}")
    except (TypeError, ValueError):
        v = {}
    return v if isinstance(v, dict) else {}
