"""Monetization: how far each channel is from the YouTube Partner Program (YPP), and earnings after approval.

* The rules are data, not code: one JSON in the owner's copy (setting "ypp_rules"), the same for every account. A
  weekly check reads YouTube's own help page and updates the numbers when they change (the old version is kept); when
  the page cannot be read for sure, nothing changes and the owner is asked to check. The Super Admin may edit the JSON.
* Progress uses what the app already has: subscribers (ChannelStat, synced every few minutes), public uploads
  (VideoStat), and YouTube Analytics for Shorts views and long-video watch hours (the Analytics API has its own quota:
  no Data API units are spent here). A missing scope is shown as "connect again", never guessed.
* Reaching 100% never means earning: YouTube reviews the application. One notification per channel and tier.
* Earnings (estimatedRevenue) need the extra scope yt-analytics-monetary.readonly ("Connect earnings").
"""
import copy
import html
import json
import logging
import math
import re
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import acl, tenant, youtube
from .db import ChannelStat, Destination, SessionLocal, VideoStat, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)

HELP_URL = "https://support.google.com/youtube/answer/72851?hl=en"
MONETARY_SCOPE = youtube.MONETARY_SCOPE
MODEL = "claude-opus-5-5"
STATUSES = ["not_applied", "applied", "approved", "rejected"]

# what each condition measures: label, window in days (None = a plain count), what to do
METRICS = {
    "subscribers": ("Subscribers", None,
                    "Ask for the subscribe in the video itself (the like + subscribe reminder), reply to comments, and keep one topic "
                    "per channel so new viewers know what they get."),
    "uploads_90d": ("Public uploads (last 90 days)", 90,
                    "Keep uploading. The autopilot posts every day, so this fills by itself while uploads are not paused."),
    "watch_hours_365d": ("Long-video watch hours (last 12 months)", 365,
                         "Only public long videos count; Shorts watch time does not. Long videos (My channels → Long videos) "
                         "add watch hours."),
    "shorts_views_90d": ("Shorts views (last 90 days)", 90,
                         "Public Shorts seen in the Shorts feed count. A strong first second and one clear topic per channel "
                         "help Shorts travel further."),
}

# Checked on YouTube's help page (support.google.com/youtube/answer/72851, en and en-IN) on 2026-12-13. That page shows
# one tier with two paths. The lower fan-funding tier (500 subscribers ...) is NOT on that page, so it is stored switched
# off: the Super Admin can switch it on in the JSON after checking YouTube Studio → Earn for the channel's country.
SEED = {
    "version": 1,
    "source": HELP_URL,
    "verified_on": "2026-12-13",
    "updated_at": "2026-12-13",
    "tiers": [
        {"key": "ypp", "name": "YouTube Partner Program (ad revenue + all features)", "active": True,
         "required": [{"metric": "subscribers", "target": 1000}],
         "paths": [[{"metric": "watch_hours_365d", "target": 4000}], [{"metric": "shorts_views_90d", "target": 10000000}]]},
        {"key": "fan", "name": "Lower tier (fan funding: memberships, Super Thanks)", "active": False,
         "note": "Not shown on YouTube's main eligibility page when last checked; switch on only after checking YouTube Studio → Earn.",
         "required": [{"metric": "subscribers", "target": 500}, {"metric": "uploads_90d", "target": 3}],
         "paths": [[{"metric": "watch_hours_365d", "target": 3000}], [{"metric": "shorts_views_90d", "target": 3000000}]]},
    ],
    "conditions": [
        "Follow the YouTube channel monetization policies",
        "Live in a country/region where the YouTube Partner Program is available",
        "No active Community Guidelines strikes on the channel",
        "2-Step Verification turned on for the Google Account",
        "Advanced features access on YouTube",
        "One active AdSense for YouTube account linked (or set it up in YouTube Studio when applying)",
    ],
    "review": "YouTube reviews the application, typically in about 1 month (sometimes longer).",
}


# ---------------------------------------------------------------- the rules (owner's copy, the same for everyone)
def rules() -> dict:
    with tenant.use(tenant.OWNER):
        raw = get_setting("ypp_rules")
    try:
        r = json.loads(raw) if raw else None
    except ValueError:
        r = None
    return r if isinstance(r, dict) and r.get("tiers") else copy.deepcopy(SEED)


def _history() -> list:
    with tenant.use(tenant.OWNER):
        raw = get_setting("ypp_rules_history")
    try:
        return json.loads(raw) if raw else []
    except ValueError:
        return []


def validate(r: dict) -> dict:
    """A rules JSON from the Super Admin (or the weekly check): known metrics, whole positive targets. Raises ValueError."""
    if not isinstance(r, dict) or not isinstance(r.get("tiers"), list) or not r["tiers"]:
        raise ValueError("The rules need a non-empty list \"tiers\".")
    keys = set()
    for t in r["tiers"]:
        if not isinstance(t, dict) or not str(t.get("key") or "").strip() or not str(t.get("name") or "").strip():
            raise ValueError("Every tier needs a \"key\" and a \"name\".")
        if t["key"] in keys:
            raise ValueError(f"Tier key {t['key']} is used twice.")
        keys.add(t["key"])
        conds = list(t.get("required") or [])
        paths = t.get("paths") or []
        if not isinstance(paths, list) or any(not isinstance(p, list) or not p for p in paths):
            raise ValueError(f"Tier {t['key']}: \"paths\" is a list of non-empty lists.")
        for p in paths:
            conds += p
        if not conds:
            raise ValueError(f"Tier {t['key']} has no condition.")
        for c in conds:
            if not isinstance(c, dict) or c.get("metric") not in METRICS:
                raise ValueError(f"Tier {t['key']}: unknown metric {c.get('metric') if isinstance(c, dict) else c!r} "
                                 f"(known: {', '.join(METRICS)}).")
            if not isinstance(c.get("target"), int) or isinstance(c.get("target"), bool) or c["target"] <= 0:
                raise ValueError(f"Tier {t['key']}: the target of {c['metric']} must be a whole number above 0.")
    if not isinstance(r.get("conditions", []), list):
        raise ValueError("\"conditions\" is a list of sentences.")
    return r


def save_rules(new: dict, why: str):
    """Store new rules; the version before is kept with its date (last 20)."""
    validate(new)
    old = rules()
    hist = _history()
    hist.append({"at": utcnow().isoformat(timespec="seconds") + "Z", "why": why, "rules": old})
    new = copy.deepcopy(new)
    new["updated_at"] = utcnow().date().isoformat()
    with tenant.use(tenant.OWNER):
        set_setting("ypp_rules_history", json.dumps(hist[-20:]))
        set_setting("ypp_rules", json.dumps(new))
    return new


def thresholds(r: dict) -> dict:
    """{tier key: {metric: target}} of every tier — what the weekly check compares."""
    out = {}
    for t in r.get("tiers") or []:
        d = {}
        for c in list(t.get("required") or []) + [c for p in t.get("paths") or [] for c in p]:
            d[c["metric"]] = c["target"]
        out[t["key"]] = d
    return out


# ---------------------------------------------------------------- what the channel has now
def _rate_subs(s, dest_id: int, now: datetime):
    last = (s.query(ChannelStat).filter(ChannelStat.destination_id == dest_id)
            .order_by(ChannelStat.at.desc()).first())
    if not last:
        return None, None, False
    old = (s.query(ChannelStat).filter(ChannelStat.destination_id == dest_id, ChannelStat.at <= now - timedelta(days=28))
           .order_by(ChannelStat.at.desc()).first())
    if old is None:  # less than 28 days of history: the oldest there is
        old = (s.query(ChannelStat).filter(ChannelStat.destination_id == dest_id).order_by(ChannelStat.at.asc()).first())
    days = (last.at - old.at).total_seconds() / 86400 if old else 0
    rate = ((last.subscribers or 0) - (old.subscribers or 0)) / days if days >= 3 else None
    return int(last.subscribers or 0), rate, bool(last.subscribers_hidden)


def measure(dest_id: int) -> dict:
    """{metric: {value, rate (per day, last 28 days) or None, status}} for one channel of this account."""
    now = utcnow()
    out = {}
    with SessionLocal() as s:
        subs, rate, hidden = _rate_subs(s, dest_id, now)
        out["subscribers"] = {"value": subs, "rate": rate, "status": "ok" if subs is not None else "waiting"}
        if hidden:
            out["subscribers"]["note"] = "The subscriber count is hidden on this channel; YouTube shows it rounded."
        pub = lambda days: (s.query(VideoStat).filter(VideoStat.destination_id == dest_id, VideoStat.privacy == "public",  # noqa: E731
                                                      VideoStat.published_at >= now - timedelta(days=days)).count())
        out["uploads_90d"] = {"value": pub(90), "rate": pub(28) / 28, "status": "ok"}
    a = analytics(dest_id)
    st = get_setting(f"ypp-an-status:{dest_id}") or ("ok" if a else "waiting")
    for m, k90, k28 in (("shorts_views_90d", "shorts_views_90d", "shorts_views_28d"),
                        ("watch_hours_365d", "watch_hours_365d", "watch_hours_28d")):
        if a:  # the last numbers stay visible when a later read failed; the note says why they are old
            out[m] = {"value": a.get(k90), "rate": (a.get(k28) or 0) / 28, "status": "ok", "at": a.get("fetched_at")}
            if st != "ok":
                out[m]["note"] = "Last read failed (" + {"reconnect": "connect the channel again with Analytics access",
                                                         "api_off": "the YouTube Analytics API is switched off",
                                                         "quota": "YouTube's daily limit"}.get(st, st[:80]) + \
                                 "); these are the numbers from " + str(a.get("fetched_at") or "")[:10] + "."
        else:
            out[m] = {"value": None, "rate": None, "status": st if st != "ok" else "waiting"}
    return out


def analytics(dest_id: int) -> dict | None:
    raw = get_setting(f"ypp-an:{dest_id}")
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _rows(r: dict) -> list[dict]:
    cols = [c["name"] for c in r.get("columnHeaders", [])]
    return [dict(zip(cols, row)) for row in r.get("rows") or []]


def _by_type(rows: list[dict]) -> dict:
    out = {}
    for r in rows:
        k = re.sub(r"[^A-Z]", "", str(r.get("creatorContentType") or "").upper())  # SHORTS / VIDEOONDEMAND / LIVESTREAM ...
        out[k] = {"views": int(r.get("views") or 0), "minutes": int(r.get("estimatedMinutesWatched") or 0)}
    return out


def sync_analytics(dest_id: int) -> dict:
    """Shorts views (90 / 28 days) and long-video watch hours (365 / 28 days) from YouTube Analytics, split by content
    type. Approximate: YouTube counts only public videos and the Shorts feed; YouTube Studio → Earn has the exact number."""
    ya = youtube.analytics_client(dest_id)  # NeedsReconnect when the login has no Analytics scope
    end = utcnow().date()

    def q(days):
        return _by_type(_rows(ya.reports().query(ids="channel==MINE", startDate=(end - timedelta(days=days)).isoformat(),
                                                 endDate=end.isoformat(), dimensions="creatorContentType",
                                                 metrics="views,estimatedMinutesWatched").execute()))
    d90, d365, d28 = q(90), q(365), q(28)
    hours = lambda d: round(sum(v["minutes"] for k, v in d.items() if k in ("VIDEOONDEMAND", "LIVESTREAM")) / 60)  # noqa: E731
    data = {"fetched_at": utcnow().isoformat(timespec="seconds") + "Z",
            "shorts_views_90d": d90.get("SHORTS", {}).get("views", 0), "shorts_views_28d": d28.get("SHORTS", {}).get("views", 0),
            "watch_hours_365d": hours(d365), "watch_hours_28d": hours(d28)}
    set_setting(f"ypp-an:{dest_id}", json.dumps(data))
    set_setting(f"ypp-an-status:{dest_id}", "ok")
    return data


# ---------------------------------------------------------------- progress math
def _cond(c: dict, m: dict) -> dict:
    label, window, todo = METRICS[c["metric"]]
    got = m.get(c["metric"]) or {}
    v, rate, target = got.get("value"), got.get("rate"), c["target"]
    row = {"metric": c["metric"], "label": label, "target": target, "value": v, "status": got.get("status", "waiting"),
           "todo": todo, "note": got.get("note"), "eta_days": None, "eta": ""}
    if v is None:
        row["pct"], row["ok"] = 0, False
        row["eta"] = {"reconnect": "Needs the channel connected again with Analytics access (My channels → Connect).",
                      "api_off": "The YouTube Analytics API is switched off in the Google project."}.get(row["status"], "Not read yet.")
        return row
    row["ok"] = v >= target  # eligibility uses the real numbers, never a rounded percentage
    row["pct"] = 100 if row["ok"] else min(99.9, math.floor(v * 1000 / target) / 10)
    if row["ok"]:
        row["eta"], row["eta_days"] = "Reached", 0
    elif not rate or rate <= 0:
        row["eta"] = "Estimate: not growing at the recent pace."
    elif window and rate * window < target:  # a rolling window: at this pace it levels off below the target
        row["eta"] = f"Estimate: at the last 28 days' pace it levels off near {int(rate * window):,} — the pace must grow."
    else:
        days = max(1, round((target - v) / rate))
        row["eta_days"] = days
        row["eta"] = f"Estimate: about {days:,} days at the last 28 days' pace (not a promise)."
    return row


def tier_progress(t: dict, m: dict) -> dict:
    req = [_cond(c, m) for c in t.get("required") or []]
    paths = [[_cond(c, m) for c in p] for p in t.get("paths") or []]
    path_pct = [min(c["pct"] for c in p) for p in paths]
    parts = [min(c["pct"] for c in req)] if req else []
    if paths:
        parts.append(max(path_pct))
    pct = min(parts) if parts else 0
    return {"key": t["key"], "name": t["name"], "note": t.get("note"), "required": req, "paths": paths,
            "path_pct": path_pct, "pct": pct,
            "eligible": bool(req or paths) and all(c["ok"] for c in req) and (not paths or any(all(c["ok"] for c in p) for p in paths))}


def channel_progress(dest_id: int, r: dict | None = None) -> list[dict]:
    r = r or rules()
    m = measure(dest_id)
    return [tier_progress(t, m) for t in r["tiers"] if t.get("active", True)]


# ---------------------------------------------------------------- notification (once per channel and tier)
def notify_reached(dest_id: int, name: str, tiers: list[dict]) -> list[str]:
    from .telegram import notify

    sent = []
    for t in tiers:
        key = f"ypp-notified:{dest_id}:{t['key']}"
        if not t["eligible"] or get_setting(key):
            continue
        if (get_setting(f"ypp-status:{dest_id}") or "not_applied") in ("applied", "approved"):
            set_setting(key, "already " + get_setting(f"ypp-status:{dest_id}"))  # nothing to tell: they applied already
            continue
        set_setting(key, utcnow().isoformat(timespec="seconds"))  # first: a failing send must not repeat every day
        notify(f"🎉 {html.escape(name)}: the numbers for “{html.escape(t['name'])}” are reached (as far as the app can measure).\n"
               "This does not start earning by itself: apply in YouTube Studio → Earn; YouTube reviews it "
               "(typically about a month). Open Monetization in the dashboard for the checklist.")
        sent.append(t["key"])
    return sent


# ---------------------------------------------------------------- earnings (after approval, extra scope)
def has_earnings_scope(dest_id: int) -> bool:
    sc = youtube.login_scopes(dest_id)
    return bool(sc) and MONETARY_SCOPE in sc


def sync_earnings(dest_id: int) -> dict:
    ya = youtube.monetary_client(dest_id)
    end = utcnow().date()
    cur = get_setting("ypp_currency") or "INR"
    q = lambda **k: _rows(ya.reports().query(ids="channel==MINE", endDate=end.isoformat(), currency=cur, **k).execute())  # noqa: E731
    days = q(startDate=(end - timedelta(days=40)).isoformat(), dimensions="day", sort="day", metrics="estimatedRevenue")
    vids = q(startDate=(end - timedelta(days=28)).isoformat(), dimensions="video", sort="-estimatedRevenue", maxResults=50,
             metrics="estimatedRevenue,views")
    data = {"fetched_at": utcnow().isoformat(timespec="seconds") + "Z", "currency": cur,
            "days": [{"day": d["day"], "revenue": round(float(d.get("estimatedRevenue") or 0), 2)} for d in days],
            "videos": [{"video_id": v["video"], "revenue": round(float(v.get("estimatedRevenue") or 0), 2),
                        "views": int(v.get("views") or 0)} for v in vids]}
    set_setting(f"ypp-earn:{dest_id}", json.dumps(data))
    set_setting(f"ypp-earn-status:{dest_id}", "ok")
    return data


def earnings_view(dest_id: int, dest_name: str = "") -> dict:
    scope = has_earnings_scope(dest_id)
    out = {"scope": scope, "status": get_setting(f"ypp-earn-status:{dest_id}") or ("waiting" if scope else "no_scope")}
    raw = get_setting(f"ypp-earn:{dest_id}") if scope else None
    if not raw:
        return out
    try:
        data = json.loads(raw)
    except ValueError:
        return out
    today = utcnow().date()
    by = {d["day"]: d["revenue"] for d in data["days"]}
    last = max(by) if by else None
    month = today.strftime("%Y-%m")
    with SessionLocal() as s:
        titles = dict(s.query(VideoStat.video_id, VideoStat.title).filter(VideoStat.destination_id == dest_id).all())
    out.update({"currency": data["currency"], "fetched_at": data["fetched_at"],
                "last_day": last, "last_day_revenue": by.get(last) if last else None,  # YouTube adds a day 2-3 days late
                "yesterday": by.get((today - timedelta(days=1)).isoformat()),
                "month": round(sum(v for k, v in by.items() if k.startswith(month)), 2),
                "videos": [{**v, "title": titles.get(v["video_id"], "")} for v in data["videos"] if v["revenue"] > 0][:30]})
    return out


# ---------------------------------------------------------------- the daily round (per account)
def _dests() -> list[tuple[int, str]]:
    with SessionLocal() as s:
        return [(d.id, d.name or "") for d in s.query(Destination).order_by(Destination.id).all()]


def _fail_status(e: Exception) -> str:
    m = str(e)
    if isinstance(e, youtube.NeedsReconnect):
        return "reconnect"
    if "has not been used" in m or "is disabled" in m:
        return "api_off"
    if "quota" in m.lower():
        return "quota"
    if "insufficient" in m.lower():
        return "reconnect"
    return "error: " + m[:160]  # e.g. a 403 for a channel without revenue reports: shown as YouTube said it


def refresh(force: bool = False) -> dict:
    """Read Analytics (and earnings, where allowed) for every channel of this account, then notify reached tiers.
    Without force at most once every 20 hours; a forced one at most every 15 minutes."""
    last = get_setting("ypp-refresh-at")
    gap = timedelta(minutes=15) if force else timedelta(hours=20)
    if last and datetime.fromisoformat(last) > utcnow() - gap:
        return {"skipped": True}
    set_setting("ypp-refresh-at", utcnow().isoformat(timespec="seconds"))
    r, out = rules(), {}
    for did, name in _dests():
        res = {}
        try:
            sync_analytics(did)
            res["analytics"] = "ok"
        except Exception as e:  # noqa: BLE001  (keep the last numbers; the page says what is missing)
            st = _fail_status(e)
            set_setting(f"ypp-an-status:{did}", st)
            res["analytics"] = st
            if st.startswith("error"):
                log.warning("monetization: analytics for channel %s: %s", did, str(e)[:200])
        if has_earnings_scope(did):
            try:
                sync_earnings(did)
                res["earnings"] = "ok"
            except Exception as e:  # noqa: BLE001
                st = _fail_status(e)
                set_setting(f"ypp-earn-status:{did}", st)
                res["earnings"] = st
        try:
            res["notified"] = notify_reached(did, name, channel_progress(did, r))
        except Exception as e:  # noqa: BLE001
            log.warning("monetization: progress for channel %s: %s", did, str(e)[:200])
        out[did] = res
    return out


def daily_due():
    """Timed job (every few hours, acts once a day per account)."""
    return refresh(force=False)


# ---------------------------------------------------------------- the weekly rules check (owner's copy, once for all)
def _page_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw))).strip()


def _num(s: str) -> int:
    s = s.replace(",", "").strip().lower()
    mult = 1
    if s.endswith("million"):
        s, mult = s[:-7].strip(), 1_000_000
    return int(round(float(s) * mult))


NUM = r"(\d[\d,]*(?:\.\d+)?(?:\s*million)?)"
RX_WATCH = re.compile(NUM + r" subscribers with " + NUM + r" (?:qualified |valid )?(?:public )?watch hours in the (?:last|past) 12 months", re.I)
RX_SHORTS = re.compile(NUM + r" subscribers with " + NUM + r" (?:qualified |valid )?(?:public )?Shorts views in the (?:last|past) 90 days", re.I)


def extract_regex(text: str) -> dict | None:
    """The main tier from the page's own sentences. None = not sure (a phrase missing, found twice with different
    numbers, or the two paths disagree on subscribers)."""
    w = {(_num(a), _num(b)) for a, b in RX_WATCH.findall(text)}
    s = {(_num(a), _num(b)) for a, b in RX_SHORTS.findall(text)}
    if len(w) != 1 or len(s) != 1:
        return None
    (sw, hours), (ss, views) = w.pop(), s.pop()
    if sw != ss:
        return None
    return {"ypp": {"subscribers": sw, "watch_hours_365d": hours, "shorts_views_90d": views}}


SCHEMA = {
    "type": "object",
    "properties": {
        "certain": {"type": "boolean"},
        "subscribers": {"type": "integer"},
        "watch_hours_12_months": {"type": "integer"},
        "shorts_views_90_days": {"type": "integer"},
        "lower_tier_present": {"type": "boolean"},
        "lower_subscribers": {"type": "integer"},
        "lower_public_uploads_90_days": {"type": "integer"},
        "lower_watch_hours_12_months": {"type": "integer"},
        "lower_shorts_views_90_days": {"type": "integer"},
    },
    "required": ["certain", "subscribers", "watch_hours_12_months", "shorts_views_90_days", "lower_tier_present",
                 "lower_subscribers", "lower_public_uploads_90_days", "lower_watch_hours_12_months", "lower_shorts_views_90_days"],
    "additionalProperties": False,
}


UNSURE = "unsure"


def extract_claude(text: str):
    """The thresholds read by Claude (structured output). None = not available (no key / no SDK); UNSURE = Claude
    could not read them for sure (then nothing changes, whatever the regex found)."""
    import os

    if not os.getenv("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        log.warning("monetization: ANTHROPIC_API_KEY is set but the anthropic package is missing")
        return None
    client = anthropic.Anthropic()
    msg = client.messages.create(
        model=MODEL, max_tokens=2000,
        output_config={"format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content":
                   "Below is the text of YouTube's help page about YouTube Partner Program eligibility. Extract the eligibility "
                   "thresholds exactly as the page states them. Main tier: subscribers, qualified public watch hours in 12 months "
                   "(long videos), qualified Shorts views in 90 days. If the page also states a lower/early tier (fan funding), "
                   "set lower_tier_present and its numbers; otherwise false and zeros. Write numbers in full (10 million = "
                   "10000000). Set certain=false if any number is unclear, missing, or the page contradicts itself.\n\n"
                   + text[:60000]}])
    if getattr(msg, "stop_reason", "") in ("refusal", "max_tokens"):
        return UNSURE
    raw = next((b.text for b in msg.content if getattr(b, "type", "") == "text"), "")
    try:
        d = json.loads(raw)
    except ValueError:
        return UNSURE
    if not d.get("certain"):
        return UNSURE
    out = {"ypp": {"subscribers": d["subscribers"], "watch_hours_365d": d["watch_hours_12_months"],
                   "shorts_views_90d": d["shorts_views_90_days"]}}
    if d.get("lower_tier_present"):
        out["fan"] = {"subscribers": d["lower_subscribers"], "uploads_90d": d["lower_public_uploads_90_days"],
                      "watch_hours_365d": d["lower_watch_hours_12_months"], "shorts_views_90d": d["lower_shorts_views_90_days"]}
    return out


SANE = {"subscribers": (50, 100_000), "uploads_90d": (1, 1000), "watch_hours_365d": (100, 100_000),
        "shorts_views_90d": (100_000, 1_000_000_000)}


def _sane(found: dict) -> bool:
    return bool(found.get("ypp")) and all(
        isinstance(v, int) and SANE[k][0] <= v <= SANE[k][1] for t in found.values() for k, v in t.items())


def _apply(r: dict, found: dict) -> dict:
    new = copy.deepcopy(r)
    for t in new["tiers"]:
        nums = found.get(t["key"])
        if not nums:
            continue
        for c in list(t.get("required") or []) + [c for p in t.get("paths") or [] for c in p]:
            if c["metric"] in nums:
                c["target"] = nums[c["metric"]]
        if t["key"] == "fan":
            t["active"], t["note"] = True, "Found on YouTube's help page by the weekly check."
    return new


def fetch_page() -> str:
    import httpx

    r = httpx.get(HELP_URL, follow_redirects=True, timeout=30, headers={"User-Agent": "Mozilla/5.0 (rules check)"})
    r.raise_for_status()
    return r.text


def check_rules(force: bool = False) -> dict:
    """Weekly: read YouTube's page; change the stored rules only when the numbers were read for sure and differ."""
    from .telegram import notify, notify_once

    with tenant.use(tenant.OWNER):
        last = get_setting("ypp_rules_checked_at")
        if not force and last and datetime.fromisoformat(last) > utcnow() - timedelta(days=7):
            return {"result": "not_due"}
        set_setting("ypp_rules_checked_at", utcnow().isoformat(timespec="seconds"))

        def done(result: str, **extra):
            set_setting("ypp_rules_check", json.dumps({"at": utcnow().isoformat(timespec="seconds") + "Z", "result": result, **extra}))
            return {"result": result, **extra}

        def unsure(why: str):
            notify_once("ypp-rules-unsure", "Monetization rules: the weekly check could not read YouTube's eligibility page "
                        f"for sure ({html.escape(why)}). Nothing was changed — please check {HELP_URL} and, if the numbers changed, "
                        "edit them in Monetization → Rules (Super Admin).", every_minutes=6 * 24 * 60)
            return done("uncertain", why=why)

        try:
            text = _page_text(fetch_page())
        except Exception as e:  # noqa: BLE001
            return unsure("page not reachable: " + str(e)[:120])
        by_regex = extract_regex(text)
        try:
            by_claude = extract_claude(text)
        except Exception as e:  # noqa: BLE001
            log.warning("monetization: Claude extraction failed: %s", str(e)[:200])
            by_claude = None  # Claude unreachable: the careful regex alone decides
        if by_claude == UNSURE:
            return unsure("Claude could not read the thresholds for sure")
        found = by_claude or by_regex
        if not found or not _sane(found):
            return unsure("the thresholds were not found clearly")
        if by_claude and by_regex and by_claude["ypp"] != by_regex["ypp"]:  # two readings disagree: do not trust either
            return unsure("two ways of reading the page gave different numbers")
        r = rules()
        new = _apply(r, found)
        if thresholds(new) == thresholds(r) and [t.get("active") for t in new["tiers"]] == [t.get("active") for t in r["tiers"]]:
            return done("same", via="claude" if by_claude else "regex")
        before, after = thresholds(r), thresholds(new)
        save_rules(new, "weekly check of " + HELP_URL)
        changes = [f"{k}.{m}: {before.get(k, {}).get(m)} → {v}" for k, d in after.items() for m, v in d.items()
                   if before.get(k, {}).get(m) != v]
        notify("Monetization rules changed on YouTube's help page; the dashboard now uses the new numbers:\n"
               + "\n".join(changes[:10]) + "\nThe old version is kept (Monetization → Rules).")
        return done("updated", via="claude" if by_claude else "regex", changes=changes)


def rules_due():
    """Timed job in the owner's copy only (the rules are shared)."""
    return check_rules(force=False)


# ---------------------------------------------------------------- the page
def overview(is_super: bool = False) -> dict:
    r = rules()
    chans = []
    for did, name in _dests():
        tiers = channel_progress(did, r)
        chans.append({"id": did, "name": name, "status": get_setting(f"ypp-status:{did}") or "not_applied",
                      "status_at": get_setting(f"ypp-status-at:{did}"), "tiers": tiers,
                      "eligible": any(t["eligible"] for t in tiers), "earnings": earnings_view(did, name),
                      "analytics_at": (analytics(did) or {}).get("fetched_at")})
    with tenant.use(tenant.OWNER):
        chk = get_setting("ypp_rules_check")
    out = {"rules": {"tiers": r["tiers"], "conditions": r.get("conditions", []), "review": r.get("review", ""),
                     "updated_at": r.get("updated_at"), "source": r.get("source", HELP_URL),
                     "history": [{"at": h.get("at"), "why": h.get("why")} for h in _history()][-5:],
                     "last_check": json.loads(chk) if chk else None},
           "channels": chans, "statuses": STATUSES, "studio_url": "https://studio.youtube.com/", "help_url": HELP_URL,
           "is_super": is_super}
    if is_super:
        out["rules_json"] = json.dumps(r, indent=2)
    return out


router = APIRouter()


def _is_super(request: Request) -> bool:
    from . import auth

    return (auth.request_identity(request) or {}).get("role") == "super"


class StatusIn(BaseModel):
    dest_id: int
    status: str = Field(max_length=20)


class RulesIn(BaseModel):
    rules: str = Field(max_length=50000)


@router.get("/api/monetization")
def page(request: Request):
    return overview(_is_super(request))


@router.post("/api/monetization/refresh")
def page_refresh(request: Request):
    res = refresh(force=True)
    return {**overview(_is_super(request)), "refreshed": not res.get("skipped")}


@router.post("/api/monetization/status")
def set_status(body: StatusIn, request: Request):
    if body.status not in STATUSES:
        raise HTTPException(400, "Status is one of: " + ", ".join(STATUSES))
    with SessionLocal() as s:
        if not s.get(Destination, body.dest_id):  # only this account's own channels exist here
            raise HTTPException(404, "No such channel")
    set_setting(f"ypp-status:{body.dest_id}", body.status)
    set_setting(f"ypp-status-at:{body.dest_id}", utcnow().date().isoformat())
    return overview(_is_super(request))


@router.get("/auth/earnings")
def connect_earnings():
    """The usual Google sign-in for a channel, asking also for the earnings scope (YouTube's 'revenue' reports)."""
    if not acl.allowed("page.monetization"):
        return RedirectResponse("/?connect_error=" + quote(acl.message("page.monetization")), status_code=302)
    if not youtube.configured():
        return RedirectResponse("/?connect_error=Save+your+Google+project+keys+first", status_code=302)
    return RedirectResponse(youtube.login_url(extra=[MONETARY_SCOPE]), status_code=302)


@router.post("/api/admin/monetization/rules")
def admin_rules(body: RulesIn, request: Request):
    try:
        new = json.loads(body.rules)
        save_rules(validate(new), "edited by the Super Admin")
    except ValueError as e:
        raise HTTPException(400, str(e)[:300])
    return overview(True)


@router.post("/api/admin/monetization/check")
def admin_check(request: Request):
    return {"check": check_rules(force=True), **overview(True)}
