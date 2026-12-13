"""Ask Claude: an AI assistant inside the dashboard that answers questions from the account's own live data.

* It only READS. Its tools wrap code the dashboard already uses (app/main.py routes, app/stats.py), run in the
  signed-in account's own copy (tenant) and with its own switches: a page that is switched off answers
  {"error": "no_access", "area": ...}. There is no tool that changes anything.
* The model: the official `anthropic` SDK, key only from the env var ANTHROPIC_API_KEY (never in code, logs or the
  browser). Without it the dashboard says "AI is not available right now".
* Who may use it: the switch `assistant.use` (app/acl.py) and the limit `ai_questions_per_day` (empty = 10 a day on a
  free trial, 50 otherwise). The Super Admin is never restricted. A monthly cost cap (Super Admin) pauses it for
  customers when the month's spend reaches it.
* Answers stream to the browser as Server-Sent Events: status, text_delta, block (a table), source (a tool that was
  used), done, error. Closing the drawer (or Stop) cancels the model's stream.
* Storage per account copy: conversations, messages (text, sources, tokens, latency, stop reason), feedback and
  every tool call (the audit log). Daily usage and cost are kept in a shared table for the limits and the cap.
"""
import asyncio
import json
import logging
import os
import re
import time
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import JSON, Column, DateTime, Float, Integer, String, Text, func

from . import accounts, acl, tenant
from .accounts import CoreBase, CoreSession
from .db import Base, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
router = APIRouter()

# ---------------------------------------------------------------- settings (env) and fixed numbers
PROMPT_VERSION = "v1"
MODEL = (os.getenv("ASSISTANT_MODEL") or "claude-opus-5-5").strip()
EFFORT = (os.getenv("ASSISTANT_EFFORT") or "medium").strip().lower()
if EFFORT not in ("low", "medium", "high", "xhigh", "max"):
    EFFORT = "medium"
MAX_TOKENS = int(os.getenv("ASSISTANT_MAX_TOKENS") or "16000")
FALLBACK_BETA = "server-side-fallback-2026-07-01"  # a refused request is answered again by a fallback model
MAX_ROUNDS = 8  # tool rounds per question; then it answers with what it has
TOOL_TIMEOUT = 15.0  # seconds per tool call
MAX_ROWS = 50
MAX_QUESTION = 2000
HISTORY = 20  # earlier messages of the conversation sent with a new question
TRIAL_PER_DAY, PAID_PER_DAY = 10, 50  # questions a day when the Super Admin set no number
DEFAULT_CAP_USD = 20.0  # monthly spend for all customers together; 0 = no cap
CFG_KEY = "assistant_cfg"  # owner's copy: {"monthly_cap_usd": n}
IST = ZoneInfo("Asia/Kolkata")
# USD per million tokens: input, output, cache read, cache write (conservative; unknown models count as Opus)
PRICES = {"claude-opus-5-5": (4.0, 20.0, 0.40, 5.0), "claude-sonnet-5-5": (2.0, 10.0, 0.20, 2.5),
          "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125)}
UNAVAILABLE = "AI is not available right now."
PAGES = {"dashboard": "Dashboard", "clips": "Clips", "sources": "Sources", "analytics": "Analytics", "viral": "Viral today",
         "ideas": "Ideas", "alerts": "Alerts", "settings": "My channels", "guide": "Setup guide"}
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def _load_prompt() -> str:
    raw = (Path(__file__).resolve().parent / "assistant_prompt.md").read_text(encoding="utf-8")
    return re.sub(r"<!--.*?-->\s*", "", raw, flags=re.S).strip()  # the version note is for people, not the model


SYSTEM = _load_prompt()


# ---------------------------------------------------------------- storage (each account's own copy)
class AiConversation(Base):
    __tablename__ = "ai_conversations"
    id = Column(Integer, primary_key=True)
    who = Column(String(20), index=True)  # "super" or "u<account id>": the Super Admin's chats stay their own
    title = Column(String(120))
    page = Column(String(20))
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow, index=True)


class AiMessage(Base):
    __tablename__ = "ai_messages"
    id = Column(Integer, primary_key=True)
    conversation_id = Column(Integer, index=True)
    role = Column(String(10))  # user | assistant
    content = Column(JSON)  # user: {"text", "prompt"}; assistant: {"text", "blocks"}
    sources = Column(JSON)  # [{"name", "args", "rows", "ms", "error"}]
    input_tokens = Column(Integer)
    output_tokens = Column(Integer)
    cache_read = Column(Integer)
    cache_write = Column(Integer)
    cost_usd = Column(Float)
    latency_ms = Column(Integer)
    stop_reason = Column(String(30))  # end_turn | max_tokens | refusal | max_rounds | cancelled | error
    model = Column(String(60))
    feedback = Column(Integer)  # 1 👍 / -1 👎
    created_at = Column(DateTime, default=utcnow)


class AiFeedback(Base):
    __tablename__ = "ai_feedback"
    id = Column(Integer, primary_key=True)
    message_id = Column(Integer, index=True)
    who = Column(String(20))
    value = Column(Integer)
    note = Column(Text)
    created_at = Column(DateTime, default=utcnow)


class AiToolCall(Base):
    """The audit log: every tool the assistant used, with what it asked for."""

    __tablename__ = "ai_tool_calls"
    id = Column(Integer, primary_key=True)
    message_id = Column(Integer, index=True)
    conversation_id = Column(Integer)
    who = Column(String(20))
    name = Column(String(60))
    args = Column(JSON)
    rows = Column(Integer)
    ms = Column(Integer)
    error = Column(String(200))
    created_at = Column(DateTime, default=utcnow)


class AiUsage(CoreBase):
    """Questions and spend per day and copy (shared: the daily limits and the monthly cap read it)."""

    __tablename__ = "ai_usage"
    id = Column(Integer, primary_key=True)
    day = Column(String(10), index=True)  # India date, YYYY-MM-DD
    tenant_id = Column(Integer, index=True)
    actor = Column(String(10))  # user | super
    questions = Column(Integer, default=0)
    input_tokens = Column(Integer, default=0)
    output_tokens = Column(Integer, default=0)
    cache_read = Column(Integer, default=0)
    cache_write = Column(Integer, default=0)
    cost_usd = Column(Float, default=0.0)


# ---------------------------------------------------------------- the client (tests put a fake one here)
make_client = None  # callable returning an Anthropic-compatible async client; None = the real SDK
_client_cache: dict = {}


def _api_key() -> str:
    return (os.environ.get("ANTHROPIC_API_KEY") or "").strip()


def _sdk():
    try:
        import anthropic

        return anthropic
    except ImportError:
        return None


def available() -> bool:
    return bool(_api_key()) and (make_client is not None or _sdk() is not None)


def _client():
    if make_client is not None:
        return make_client()
    key = _api_key()
    hit = _client_cache.get("c")
    if hit and hit[0] == key:
        return hit[1]
    c = _sdk().AsyncAnthropic(api_key=key, max_retries=2, timeout=120.0)
    _client_cache["c"] = (key, c)
    return c


def _error_text(e: Exception) -> tuple[str, bool]:
    """(what the person reads, may the question be refunded) — the SDK's typed errors, most specific first."""
    a = _sdk()
    if a is not None:
        if isinstance(e, (a.AuthenticationError, a.PermissionDeniedError)):
            log.error("assistant: the API key was refused (%s)", type(e).__name__)
            return UNAVAILABLE, True
        if isinstance(e, a.NotFoundError):
            log.error("assistant: model %s not found", MODEL)
            return UNAVAILABLE, True
        if isinstance(e, a.RateLimitError):
            return "The AI is busy right now. Try again in a minute.", True
        if isinstance(e, a.BadRequestError):
            log.error("assistant: bad request: %s", getattr(e, "message", "")[:300])
            return "This question could not be answered. Try asking it in a different way.", True
        if isinstance(e, a.APIStatusError):
            return "The AI service has a problem right now. Try again in a few minutes.", True
        if isinstance(e, a.APITimeoutError):
            return "The AI took too long to answer. Try again.", True
        if isinstance(e, a.APIConnectionError):
            return "The server could not reach the AI service. Try again in a minute.", True
    log.exception("assistant: unexpected error", exc_info=e)
    return "Something went wrong while answering. Try again.", True


# ---------------------------------------------------------------- small helpers
def _now_ist() -> datetime:
    return datetime.now(IST)


def _today() -> str:
    return _now_ist().strftime("%Y-%m-%d")


def _ist(v) -> str | None:
    """An ISO time from the app (UTC, "...Z") or a naive UTC datetime as India time: "13 Dec 2026, 10:30"."""
    if not v:
        return None
    try:
        dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo("UTC"))
    return dt.astimezone(IST).strftime("%d %b %Y, %H:%M")


def _utc(v) -> datetime | None:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=None) if dt.tzinfo is None else dt.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def _clean(v):
    """No e-mail address leaves a tool, whatever text it is in."""
    if isinstance(v, str):
        return EMAIL_RE.sub("[email hidden]", v)
    if isinstance(v, list):
        return [_clean(x) for x in v]
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    return v


def _short(v, n: int = 200):
    v = (v or "").strip() if isinstance(v, str) else v
    return v[:n] + "…" if isinstance(v, str) and len(v) > n else v


def _cap(rows: list, n: int) -> dict:
    n = max(1, min(int(n), MAX_ROWS))
    return {"rows": rows[:n], "row_count": min(len(rows), n), "truncated": len(rows) > n}


def _channel_names() -> dict:
    from .db import Destination

    with SessionLocal() as s:
        return {d.id: d.name for d in s.query(Destination.id, Destination.name)}


def _main():
    from . import main

    return main


# ---------------------------------------------------------------- the tools (read-only; wrap the dashboard's own code)
def t_dashboard(a: dict) -> dict:
    from . import quota

    st = _main().stats()
    q = quota.summary()
    return {"clips_by_status": st["clips"], "sources": st["sources"], "youtube_channels": st["destinations"],
            "videos_analyzed": st["videos_analyzed"],
            "youtube_daily_budget": {"used": q.get("used"), "limit": q.get("limit"), "uploads_left_today": q.get("uploads_left"),
                                     "resets_at": _ist(q.get("resets_at"))}}


def t_queue(a: dict) -> dict:
    cards = _main().list_clips(status="queued,uploading", limit=200)
    names = _channel_names()
    cards.sort(key=lambda c: c.get("publish_at") or "9999")
    rows = [{"clip_id": c["id"], "title": _short(c.get("title"), 120), "status": c.get("status"),
             "upload_time": _ist(c.get("publish_at")) or "next free slot", "channel": names.get(c.get("destination_id")),
             "source_video": _short(c.get("source_title"), 100)} for c in cards]
    return {"period": "everything waiting to upload, soonest first", **_cap(rows, a["limit"])}


def t_recent(a: dict) -> dict:
    from .db import VideoStat

    since = utcnow() - timedelta(days=a["days"])
    cards = _main().list_clips(status="uploaded", limit=200)
    names = _channel_names()
    picked = []
    for c in cards:
        when = _utc(c.get("publish_at")) or _utc(c.get("attempted_at")) or _utc(c.get("created_at"))
        if when and when >= since:
            picked.append((when, c))
    picked.sort(key=lambda x: x[0], reverse=True)
    show_views = acl.allowed("page.analytics")
    views = {}
    ids = [c.get("youtube_id") for _w, c in picked if c.get("youtube_id")]
    if show_views and ids:
        with SessionLocal() as s:
            views = {v.video_id: v for v in s.query(VideoStat).filter(VideoStat.video_id.in_(ids))}
    rows = []
    for when, c in picked:
        v = views.get(c.get("youtube_id"))
        row = {"clip_id": c["id"], "title": _short(c.get("title"), 120), "published": _ist(when),
               "channel": names.get(c.get("destination_id")), "on_youtube": c.get("yt_state") or "ok"}
        if show_views:
            row.update({"views": v.views if v else None, "likes": v.likes if v else None, "comments": v.comments if v else None,
                        "privacy": v.privacy if v else None})
        rows.append(row)
    out = {"period": f"uploaded in the last {a['days']} days (India time now {_ist(utcnow())})", **_cap(rows, a["limit"])}
    if not show_views:
        out["views"] = {"error": "no_access", "area": PAGES["analytics"]}
    elif rows and not views:
        out["views_note"] = "No view numbers synced yet for these videos."
    return out


def t_failed(a: dict) -> dict:
    since = utcnow() - timedelta(days=a["days"])
    cards = _main().list_clips(status="failed", limit=200)
    rows = []
    for c in cards:
        when = _utc(c.get("attempted_at")) or _utc(c.get("created_at"))
        if when and when >= since:
            rows.append({"clip_id": c["id"], "title": _short(c.get("title"), 120), "failed_at": _ist(when),
                         "error": _short(c.get("error"), 300) or "no error text saved"})
    return {"period": f"failed in the last {a['days']} days", **_cap(rows, a["limit"])}


def t_sources(a: dict) -> dict:
    from .db import Clip, Project

    srcs = _main().list_channels()
    names = _channel_names()
    with SessionLocal() as s:
        made = dict(s.query(Project.channel_ref, func.count(Clip.id)).join(Clip, Clip.project_id == Project.id)
                    .filter(Project.channel_ref.isnot(None)).group_by(Project.channel_ref))
        up = dict(s.query(Project.channel_ref, func.count(Clip.id)).join(Clip, Clip.project_id == Project.id)
                  .filter(Project.channel_ref.isnot(None), Clip.status == "uploaded").group_by(Project.channel_ref))
    rows = [{"source_id": c["id"], "name": _short(c.get("name") or c.get("query"), 120), "kind": c.get("kind"),
             "running": bool(c.get("auto")), "clips_made": made.get(c["id"], 0), "clips_uploaded": up.get(c["id"], 0),
             "last_run": _ist(c.get("last_run")), "last_result": _short(c.get("last_status"), 200),
             "uploads_to": names.get(c.get("destination_id"))} for c in srcs]
    rows.sort(key=lambda r: r["clips_made"], reverse=True)
    return {"period": "all sources, most clips first (counts are all-time)", **_cap(rows, a["limit"])}


def t_analytics(a: dict) -> dict:
    from .stats import overview

    o = overview()
    chans = [{"channel": c["name"], "subscribers": None if c.get("subscribers_hidden") else c.get("subscribers"),
              "subscribers_hidden": bool(c.get("subscribers_hidden")), "total_views": c.get("views"), "videos": c.get("videos"),
              "views_last_24h": c.get("views_24h"), "subscribers_last_24h": c.get("subs_24h"),
              "views_last_7d": c.get("views_7d"), "subscribers_last_7d": c.get("subs_7d"),
              "watch_hours_28d": round(c["watch"]["minutes_28d"] / 60, 1) if (c.get("watch") or {}).get("minutes_28d") is not None else None,
              "health_score": (c.get("health") or {}).get("score"), "last_sync": _ist(c.get("synced_at"))} for c in o["channels"]]
    vids = sorted(o["videos"], key=lambda v: v.get("views") or 0, reverse=True)
    top = [{"title": _short(v.get("title"), 120), "channel": v.get("channel"), "published": _ist(v.get("published_at")),
            "privacy": v.get("privacy"), "views": v.get("views"), "likes": v.get("likes"), "comments": v.get("comments"),
            "new_views_since_last_sync": v.get("new_views")} for v in vids]
    out = {"channels": chans, "top_videos": _cap(top, a["top_videos"]),
           "period": "latest sync from YouTube; 24h / 7d are changes since then"}
    if not chans:
        out["note"] = "No YouTube channel is connected, or no stats were synced yet."
    return out


def t_alerts(a: dict) -> dict:
    m = _main()
    items = [{"level": i.get("level"), "problem": _short(i.get("text"), 300)} for i in m.health().get("items", [])]
    yt = [{"kind": x.get("kind"), "message": _short(x.get("message"), 300), "at": _ist(x.get("created_at")),
           "clip_id": x.get("clip_id"), "seen": bool(x.get("seen"))} for x in m.list_alerts().get("alerts", [])]
    return {"problems_now": _cap(items, a["limit"]), "youtube_alerts": _cap(yt, a["limit"]),
            "period": "problems right now, and YouTube alerts newest first"}


def _obj(props: dict, desc: dict) -> dict:
    return {"type": "object", "properties": {k: {**v, "description": desc[k]} for k, v in props.items()},
            "required": list(props), "additionalProperties": False}


INT = {"type": "integer"}
# name -> (function, the page switch it needs, description, schema, bounds). The order is fixed (prompt caching).
TOOLS = {
    "get_dashboard_summary": (t_dashboard, "page.dashboard",
                              "Counts of clips by status (draft, rendered = waiting for review, queued, uploaded, failed), number of "
                              "sources and YouTube channels, and today's YouTube upload budget.", _obj({}, {}), {}),
    "get_upload_queue": (t_queue, "page.clips",
                         "Clips waiting to upload (queued or uploading), soonest upload time first, with channel and source video.",
                         _obj({"limit": INT}, {"limit": "How many rows, 1-50."}), {"limit": (1, 50)}),
    "get_recent_uploads": (t_recent, "page.clips",
                           "Videos uploaded to YouTube in the last N days, newest first, with views, likes and comments when synced.",
                           _obj({"days": INT, "limit": INT}, {"days": "Look back this many days, 1-90.", "limit": "How many rows, 1-50."}),
                           {"days": (1, 90), "limit": (1, 50)}),
    "get_failed_clips": (t_failed, "page.clips",
                         "Clips that failed (download, render or upload) in the last N days, with the saved error text.",
                         _obj({"days": INT, "limit": INT}, {"days": "Look back this many days, 1-90.", "limit": "How many rows, 1-50."}),
                         {"days": (1, 90), "limit": (1, 50)}),
    "get_sources": (t_sources, "page.sources",
                    "The sources (channels, topics, trending, reels) with whether they run, how many clips each made and uploaded "
                    "(all-time), and the last run's result.",
                    _obj({"limit": INT}, {"limit": "How many rows, 1-50."}), {"limit": (1, 50)}),
    "get_channel_analytics": (t_analytics, "page.analytics",
                              "YouTube channel numbers from the latest sync: subscribers, views, changes in the last 24 hours and 7 days, "
                              "watch hours (28 days), health score, and the most viewed videos.",
                              _obj({"top_videos": INT}, {"top_videos": "How many top videos, 1-50."}), {"top_videos": (1, 50)}),
    "get_alerts_and_problems": (t_alerts, "page.alerts",
                                "Problems that need attention right now (with what to do) and YouTube alerts (video deleted, blocked, "
                                "copyright), newest first.",
                                _obj({"limit": INT}, {"limit": "How many rows of each list, 1-50."}), {"limit": (1, 50)}),
    "show_table": (None, None,
                   "Show a table to the person in the chat. Use it for 4 or more rows with several fields, with values copied from "
                   "tool results only. At most 8 columns and 50 rows.",
                   _obj({"title": {"type": "string"}, "columns": {"type": "array", "items": {"type": "string"}},
                         "rows": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}},
                        {"title": "A short title.", "columns": "Column headings.", "rows": "Rows; each has one text per column."}),
                   {}),
}
TOOL_DEFS = [{"name": n, "description": d, "input_schema": sch, "strict": True} for n, (_f, _k, d, sch, _b) in TOOLS.items()]


def validate(name: str, args) -> str | None:
    """None when the input is fine, else why not (the model gets it back as an error and can try again)."""
    if name not in TOOLS:
        return f"There is no tool called {name!r}. Only the listed read-only tools exist."
    _f, _k, _d, sch, bounds = TOOLS[name]
    if not isinstance(args, dict):
        return "The input must be an object."
    extra = set(args) - set(sch["properties"])
    if extra:
        return f"Unknown field(s): {', '.join(sorted(extra))}."
    missing = [k for k in sch["required"] if k not in args]
    if missing:
        return f"Missing field(s): {', '.join(missing)}."
    for k, (lo, hi) in bounds.items():
        v = args[k]
        if not isinstance(v, int) or isinstance(v, bool) or not lo <= v <= hi:
            return f"{k} must be a whole number from {lo} to {hi}."
    if name == "show_table":
        cols, rows = args["columns"], args["rows"]
        if not isinstance(args["title"], str) or len(args["title"]) > 120:
            return "title must be a text of at most 120 characters."
        if not isinstance(cols, list) or not 1 <= len(cols) <= 8 or not all(isinstance(c, str) and len(c) <= 60 for c in cols):
            return "columns must be 1-8 short texts."
        if not isinstance(rows, list) or len(rows) > MAX_ROWS:
            return f"rows must be a list of at most {MAX_ROWS} rows."
        for r in rows:
            if not isinstance(r, list) or len(r) != len(cols) or not all(isinstance(x, str) and len(x) <= 300 for x in r):
                return "every row must have exactly one short text per column."
    return None


class Ctx:
    """Who is asking, fixed for the whole question (the stream runs after the request's own context)."""

    def __init__(self, who: dict | None):
        who = who or {"role": "super", "tenant": tenant.OWNER}
        self.tid = int(who.get("tenant") or tenant.OWNER)
        self.super = who.get("role") != "user"
        self.account_id = who.get("account_id")
        self.viewing = bool(who.get("viewing"))
        self.key = "super" if self.super else f"u{self.account_id}"
        self.plan = ""
        self.trial = False


def _call_tool(fn, area: str | None, args: dict, ctx: Ctx) -> dict:
    with tenant.use(ctx.tid), (acl.as_super() if ctx.super else nullcontext()):
        if area and not acl.allowed(area):
            return {"error": "no_access", "area": PAGES.get(area.split(".", 1)[1], area)}
        return _clean(fn(args))


async def run_tool(name: str, args, ctx: Ctx) -> dict:
    """{"result": dict, "is_error": bool, "rows": int, "ms": int, "error": str|None}. Never raises."""
    t0 = time.monotonic()
    bad = validate(name, args)
    if bad:
        return {"result": {"error": "invalid_input", "detail": bad}, "is_error": True, "rows": 0, "ms": 0, "error": bad[:200]}
    fn, area, *_ = TOOLS[name]
    if fn is None:  # show_table: nothing to read, the browser draws it
        return {"result": {"shown": True}, "is_error": False, "rows": len(args["rows"]), "ms": 0, "error": None}
    try:
        res = await asyncio.wait_for(asyncio.to_thread(_call_tool, fn, area, dict(args), ctx), TOOL_TIMEOUT)
    except asyncio.TimeoutError:
        return {"result": {"error": "timeout", "detail": "This data took too long to read."}, "is_error": True, "rows": 0,
                "ms": int((time.monotonic() - t0) * 1000), "error": "timeout"}
    except Exception as e:  # noqa: BLE001  (one broken tool must not break the answer)
        log.warning("assistant tool %s failed", name, exc_info=True)
        return {"result": {"error": "failed", "detail": "This data could not be read right now."}, "is_error": True, "rows": 0,
                "ms": int((time.monotonic() - t0) * 1000), "error": type(e).__name__}
    rows = 0
    for v in res.values() if isinstance(res, dict) else ():
        if isinstance(v, dict) and "row_count" in v:
            rows += v["row_count"]
    rows += res.get("row_count", 0) if isinstance(res, dict) else 0
    if isinstance(res, dict) and isinstance(res.get("channels"), list):
        rows += len(res["channels"])
    return {"result": res, "is_error": False, "rows": rows, "ms": int((time.monotonic() - t0) * 1000),
            "error": "no_access" if isinstance(res, dict) and res.get("error") == "no_access" else None}


# ---------------------------------------------------------------- limits, the monthly cap, usage
def config() -> dict:
    with tenant.use(tenant.OWNER):
        try:
            raw = json.loads(get_setting(CFG_KEY) or "{}")
        except ValueError:
            raw = {}
    cap = raw.get("monthly_cap_usd", DEFAULT_CAP_USD)
    try:
        cap = max(0.0, float(cap))
    except (TypeError, ValueError):
        cap = DEFAULT_CAP_USD
    return {"monthly_cap_usd": cap}


def daily_limit(ctx: Ctx) -> int | None:
    """Questions a day for this account (None = no limit: the Super Admin)."""
    if ctx.super:
        return None
    eff = acl.effective(ctx.account_id) or {}
    n = (eff.get("limits") or {}).get("ai_questions_per_day")
    if n:
        return int(n)
    a = accounts.get(ctx.account_id)
    return TRIAL_PER_DAY if a is not None and a.trial else PAID_PER_DAY


def _usage_row(s, ctx: Ctx, day: str) -> AiUsage:
    actor = "super" if ctx.super else "user"
    row = s.query(AiUsage).filter(AiUsage.day == day, AiUsage.tenant_id == ctx.tid, AiUsage.actor == actor).first()
    if row is None:
        row = AiUsage(day=day, tenant_id=ctx.tid, actor=actor, questions=0, input_tokens=0, output_tokens=0, cache_read=0,
                      cache_write=0, cost_usd=0.0)
        s.add(row)
        s.flush()
    return row


def month_spend(customers_only: bool = True) -> float:
    """This month's AI spend. The monthly cap counts only customers' questions (the owner's own never pause them)."""
    with CoreSession() as s:
        q = s.query(func.coalesce(func.sum(AiUsage.cost_usd), 0.0)).filter(AiUsage.day.like(_today()[:7] + "%"))
        if customers_only:
            q = q.filter(AiUsage.actor == "user")
        return float(q.scalar() or 0)


def used_today(ctx: Ctx) -> int:
    actor = "super" if ctx.super else "user"
    with CoreSession() as s:
        row = s.query(AiUsage).filter(AiUsage.day == _today(), AiUsage.tenant_id == ctx.tid, AiUsage.actor == actor).first()
        return int(row.questions or 0) if row else 0


def reserve(ctx: Ctx) -> tuple[str | None, str | None, int | None]:
    """Count one question before it is asked: (error code, message, questions left after this one)."""
    limit = daily_limit(ctx)
    if not ctx.super:
        cap = config()["monthly_cap_usd"]
        if cap and month_spend() >= cap:
            return ("budget", "Ask Claude is paused until the 1st of next month: this month's AI budget is used up. "
                    f"Or {acl.ASK} for more.", 0)
    with CoreSession() as s:
        row = _usage_row(s, ctx, _today())
        if limit is not None and (row.questions or 0) >= limit:
            return ("limit", f"You have used today's {limit} AI question{'' if limit == 1 else 's'}. You can ask again tomorrow, "
                    f"or {acl.ASK} for a higher limit.", 0)
        row.questions = (row.questions or 0) + 1
        s.commit()
        return None, None, (None if limit is None else max(0, limit - row.questions))


def refund(ctx: Ctx):
    with CoreSession() as s:
        row = _usage_row(s, ctx, _today())
        row.questions = max(0, (row.questions or 0) - 1)
        s.commit()


def cost_of(u: dict, model: str = MODEL) -> float:
    p_in, p_out, p_read, p_write = PRICES.get(model, PRICES["claude-opus-5-5"])
    return round((u["input"] * p_in + u["output"] * p_out + u["cache_read"] * p_read + u["cache_write"] * p_write) / 1e6, 6)


def add_usage(ctx: Ctx, u: dict, cost: float):
    with CoreSession() as s:
        row = _usage_row(s, ctx, _today())
        row.input_tokens = (row.input_tokens or 0) + u["input"]
        row.output_tokens = (row.output_tokens or 0) + u["output"]
        row.cache_read = (row.cache_read or 0) + u["cache_read"]
        row.cache_write = (row.cache_write or 0) + u["cache_write"]
        row.cost_usd = float(row.cost_usd or 0) + cost
        s.commit()


# ---------------------------------------------------------------- conversations
def _conv(s, ctx: Ctx, cid: int) -> AiConversation:
    c = s.get(AiConversation, cid)
    if c is None or c.who != ctx.key:  # another person's chat in this copy (the Super Admin's) is not there for them
        raise HTTPException(404, "This chat does not exist.")
    return c


def _msg_public(m: AiMessage) -> dict:
    c = m.content or {}
    return {"id": m.id, "role": m.role, "text": c.get("text") or "", "blocks": c.get("blocks") or [], "sources": m.sources or [],
            "stop_reason": m.stop_reason, "feedback": m.feedback, "at": m.created_at.isoformat() + "Z" if m.created_at else None}


def _start(ctx: Ctx, cid: int | None, question: str, prompt: str, page: str | None) -> tuple[int, list, int]:
    """The conversation (new or existing), its earlier messages for the model, and the new user message's id."""
    with tenant.use(ctx.tid), SessionLocal() as s:
        if cid:
            conv = _conv(s, ctx, cid)
        else:
            conv = AiConversation(who=ctx.key, title=_short(question.replace("\n", " "), 60), page=page, created_at=utcnow())
            s.add(conv)
            s.flush()
        rows = (s.query(AiMessage).filter(AiMessage.conversation_id == conv.id).order_by(AiMessage.id.desc()).limit(HISTORY).all())
        history = []
        for m in reversed(rows):
            c = m.content or {}
            text = c.get("prompt") if m.role == "user" else c.get("text")
            if text:
                history.append({"role": m.role, "content": text})
        while history and history[0]["role"] != "user":
            history.pop(0)
        um = AiMessage(conversation_id=conv.id, role="user", content={"text": question, "prompt": prompt}, created_at=utcnow())
        s.add(um)
        conv.updated_at = utcnow()
        s.commit()
        return conv.id, history, um.id


def _finish(ctx: Ctx, cid: int, out: dict) -> int:
    with tenant.use(ctx.tid), SessionLocal() as s:
        m = AiMessage(conversation_id=cid, role="assistant", content={"text": out["text"], "blocks": out["blocks"]},
                      sources=out["sources"], input_tokens=out["usage"]["input"], output_tokens=out["usage"]["output"],
                      cache_read=out["usage"]["cache_read"], cache_write=out["usage"]["cache_write"], cost_usd=out["cost"],
                      latency_ms=out["ms"], stop_reason=out["stop"], model=MODEL, created_at=utcnow())
        s.add(m)
        s.flush()
        for t in out["sources"]:
            s.add(AiToolCall(message_id=m.id, conversation_id=cid, who=ctx.key, name=t["name"], args=t["args"], rows=t["rows"],
                             ms=t["ms"], error=t.get("error"), created_at=utcnow()))
        conv = s.get(AiConversation, cid)
        if conv:
            conv.updated_at = utcnow()
        s.commit()
        return m.id


def _profile(ctx: Ctx):
    if ctx.super:
        return
    a = accounts.get(ctx.account_id)
    eff = acl.effective(ctx.account_id) or {}
    ctx.plan = eff.get("plan") or (a.plan if a else "") or ""
    ctx.trial = bool(a and a.trial)


def compose(ctx: Ctx, question: str, page: str | None) -> str:
    """The user message: who is asking, today's date and the page — here and not in the system prompt (caching)."""
    if ctx.super:
        role = "the Super Admin, looking at a customer's dashboard" if ctx.viewing else "the Super Admin (owner of this system)"
    else:
        role = "a customer account" + (f" on the plan “{ctx.plan}”" if ctx.plan else "") + (" (free trial)" if ctx.trial else "")
    lines = [f"Signed in as: {role}", f"Today: {_now_ist().strftime('%A %d %b %Y, %H:%M')} India time"]
    if page in PAGES:
        lines.append(f"Page open in the dashboard: {PAGES[page]}")
    return "<context>\n" + "\n".join(lines) + "\n</context>\n\n<question>\n" + question + "\n</question>"


# ---------------------------------------------------------------- the answer (Server-Sent Events)
def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


_busy: set = set()


class QueryIn(BaseModel):
    question: str = Field("", max_length=MAX_QUESTION)
    conversation_id: int | None = None
    page: str | None = Field(None, max_length=20)
    resume: bool = False  # "Continue" after an answer that was cut off (max_tokens)


def _usage_of(msg) -> dict:
    u = getattr(msg, "usage", None)
    g = lambda k: int(getattr(u, k, 0) or 0) if u is not None else 0  # noqa: E731
    return {"input": g("input_tokens"), "output": g("output_tokens"), "cache_read": g("cache_read_input_tokens"),
            "cache_write": g("cache_creation_input_tokens")}


def _params(messages: list, force_answer: bool) -> dict:
    return dict(model=MODEL, max_tokens=MAX_TOKENS,
                system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
                tools=TOOL_DEFS, tool_choice={"type": "none"} if force_answer else {"type": "auto"},
                thinking={"type": "adaptive"}, output_config={"effort": EFFORT},
                cache_control={"type": "ephemeral"},  # the conversation so far is cached too, for the next round
                betas=[FALLBACK_BETA], fallbacks="default", messages=messages)


async def answer(ctx: Ctx, body: QueryIn, request: Request | None = None):
    """The whole question as a stream of SSE strings. Checks first, then the tool loop, then the saved answer."""
    question = "Continue your previous answer exactly where it stopped." if body.resume else (body.question or "").strip()
    shown = "Continue" if body.resume else question
    page = body.page if body.page in PAGES else None
    if not question:
        yield sse("error", {"code": "empty", "message": "Type a question first."})
        return
    if not available():
        yield sse("error", {"code": "unavailable", "message": UNAVAILABLE})
        return
    allowed = await asyncio.to_thread(_allowed, ctx)
    if not allowed:
        yield sse("error", {"code": "no_access", "message": acl.message("assistant.use")})
        return
    lock = (ctx.tid, ctx.key)
    if lock in _busy:
        yield sse("error", {"code": "busy", "message": "Still answering your previous question. Wait for it or press Stop."})
        return
    _busy.add(lock)
    reserved, finished, cid = False, False, None
    out = {"text": "", "blocks": [], "sources": [], "usage": {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
           "cost": 0.0, "ms": 0, "stop": "cancelled"}
    t0 = time.monotonic()
    try:
        code, msg, left = await asyncio.to_thread(reserve, ctx)
        if code:
            yield sse("error", {"code": code, "message": msg, "remaining": left})
            return
        reserved = True
        await asyncio.to_thread(_profile, ctx)
        prompt = compose(ctx, question, page)
        try:
            cid, history, _uid = await asyncio.to_thread(_start, ctx, body.conversation_id, shown, prompt, page)
        except HTTPException as e:
            await asyncio.to_thread(refund, ctx)
            reserved = False
            yield sse("error", {"code": "not_found", "message": e.detail})
            return
        yield sse("status", {"conversation_id": cid, "text": "Looking up the data…"})
        messages = history + [{"role": "user", "content": prompt}]
        client = _client()
        rounds, pauses, force, texts, got_output = 0, 0, False, [], False
        stop = "end_turn"
        while True:
            if request is not None and await request.is_disconnected():
                raise asyncio.CancelledError
            round_text = []
            try:
                async with client.beta.messages.stream(**_params(messages, force)) as stream:
                    async for ev in stream:
                        if getattr(ev, "type", None) == "text" and ev.text:
                            got_output = True
                            round_text.append(ev.text)
                            yield sse("text_delta", {"text": ev.text})
                    final = await stream.get_final_message()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001  (typed SDK errors are told apart in _error_text)
                text, may_refund = _error_text(e)
                if may_refund and not got_output and reserved and rounds == 0:
                    await asyncio.to_thread(refund, ctx)
                    reserved = False
                out["stop"], out["text"] = "error", "".join(texts + round_text)
                yield sse("error", {"code": "api", "message": text, "retry": True})
                return
            u = _usage_of(final)
            for k in out["usage"]:
                out["usage"][k] += u[k]
            log.info("assistant round %d: in=%d out=%d cache_read=%d cache_write=%d stop=%s", rounds + 1, u["input"], u["output"],
                     u["cache_read"], u["cache_write"], getattr(final, "stop_reason", None))
            content = list(getattr(final, "content", None) or [])
            final_text = "".join(getattr(b, "text", "") or "" for b in content if getattr(b, "type", None) == "text")
            if final_text:
                texts.append(final_text)
            stop = getattr(final, "stop_reason", None) or "end_turn"
            tool_uses = [b for b in content if getattr(b, "type", None) == "tool_use"]
            if stop == "refusal":
                texts = ["I can't help with that request. I can answer questions about this dashboard's data."]
                break
            if stop == "max_tokens":
                break
            if stop == "pause_turn":
                pauses += 1
                if pauses > 3:
                    break
                messages.append({"role": "assistant", "content": content})
                continue
            if stop != "tool_use" or not tool_uses:
                break
            if force:  # it was told to answer without tools and still asked for one
                stop = "max_rounds"
                break
            messages.append({"role": "assistant", "content": content})
            yield sse("status", {"text": "Looking up the data…"})
            results = await asyncio.gather(*[run_tool(b.name, b.input, ctx) for b in tool_uses])
            blocks = []
            for b, r in zip(tool_uses, results):
                src = {"name": b.name, "args": b.input if isinstance(b.input, dict) else {}, "rows": r["rows"], "ms": r["ms"],
                       "error": r["error"]}
                if b.name == "show_table" and not r["is_error"]:
                    tbl = {"type": "table", "title": b.input["title"], "columns": b.input["columns"], "rows": b.input["rows"]}
                    out["blocks"].append(tbl)
                    yield sse("block", tbl)
                    src["args"] = {"title": b.input["title"]}  # the rows are in the block, not repeated in the audit log
                out["sources"].append(src)
                if b.name != "show_table":
                    yield sse("source", src)
                blocks.append({"type": "tool_result", "tool_use_id": b.id, "is_error": r["is_error"],
                               "content": json.dumps(r["result"], ensure_ascii=False, default=str)})
            rounds += 1
            if rounds >= MAX_ROUNDS:
                force = True
                blocks.append({"type": "text", "text": "Tool limit reached. Answer now with the data you already have; "
                                                       "say if something could not be looked up."})
            messages.append({"role": "user", "content": blocks})
        out["text"] = "\n\n".join(t.strip() for t in texts if t.strip())
        out["stop"] = "max_rounds" if force and stop not in ("refusal", "max_tokens") else stop
        out["cost"] = cost_of(out["usage"])
        out["ms"] = int((time.monotonic() - t0) * 1000)
        mid = await asyncio.to_thread(_finish, ctx, cid, out)
        await asyncio.to_thread(add_usage, ctx, out["usage"], out["cost"])
        finished = True
        yield sse("done", {"message_id": mid, "conversation_id": cid, "stop_reason": out["stop"], "text": out["text"],
                           "can_continue": out["stop"] == "max_tokens", "remaining": left,
                           "usage": {**out["usage"], "cost_usd": out["cost"]}, "ms": out["ms"]})
    finally:
        _busy.discard(lock)
        if not finished and cid is not None:  # Stop, a closed drawer or an error: keep what was said and what it cost
            out["ms"] = int((time.monotonic() - t0) * 1000)
            out["cost"] = cost_of(out["usage"])
            try:
                _finish(ctx, cid, out)
                if any(out["usage"].values()):
                    add_usage(ctx, out["usage"], out["cost"])
            except Exception:  # noqa: BLE001
                log.warning("assistant: could not save an unfinished answer", exc_info=True)


def _allowed(ctx: Ctx) -> bool:
    if ctx.super:
        return True
    with tenant.use(ctx.tid):
        return acl.allowed("assistant.use")


def _ctx(request: Request) -> Ctx:
    return Ctx(getattr(request.state, "who", None))


# ---------------------------------------------------------------- routes (each has its line in acl.ROUTES)
@router.post("/api/assistant/query")
async def assistant_query(body: QueryIn, request: Request):
    ctx = _ctx(request)
    return StreamingResponse(answer(ctx, body, request), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/api/assistant/status")
def assistant_status(request: Request):
    """For the dashboard: show the button? is the AI there? how many questions are left today?"""
    ctx = _ctx(request)
    allowed = _allowed(ctx)
    out = {"allowed": allowed, "available": available(), "limit": None, "remaining": None}
    if allowed and not ctx.super:
        lim = daily_limit(ctx)
        out["limit"], out["remaining"] = lim, max(0, lim - used_today(ctx))
        cap = config()["monthly_cap_usd"]
        out["paused"] = bool(cap and month_spend() >= cap)
    return out


@router.get("/api/assistant/conversations")
def assistant_conversations(request: Request):
    ctx = _ctx(request)
    with SessionLocal() as s:
        rows = (s.query(AiConversation).filter(AiConversation.who == ctx.key).order_by(AiConversation.updated_at.desc()).limit(30).all())
        return [{"id": c.id, "title": c.title, "page": c.page, "updated_at": c.updated_at.isoformat() + "Z" if c.updated_at else None}
                for c in rows]


@router.get("/api/assistant/conversations/{cid}")
def assistant_conversation(cid: int, request: Request):
    ctx = _ctx(request)
    with SessionLocal() as s:
        c = _conv(s, ctx, cid)
        msgs = s.query(AiMessage).filter(AiMessage.conversation_id == c.id).order_by(AiMessage.id).all()
        return {"id": c.id, "title": c.title, "page": c.page, "messages": [_msg_public(m) for m in msgs]}


class ConvIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)


@router.patch("/api/assistant/conversations/{cid}")
def assistant_rename(cid: int, body: ConvIn, request: Request):
    ctx = _ctx(request)
    with SessionLocal() as s:
        c = _conv(s, ctx, cid)
        c.title = body.title.strip()[:80] or c.title
        s.commit()
        return {"id": c.id, "title": c.title}


@router.delete("/api/assistant/conversations/{cid}")
def assistant_delete(cid: int, request: Request):
    ctx = _ctx(request)
    with SessionLocal() as s:
        c = _conv(s, ctx, cid)
        ids = [m.id for m in s.query(AiMessage.id).filter(AiMessage.conversation_id == c.id)]
        if ids:
            s.query(AiFeedback).filter(AiFeedback.message_id.in_(ids)).delete(synchronize_session=False)
        s.query(AiToolCall).filter(AiToolCall.conversation_id == c.id).delete(synchronize_session=False)
        s.query(AiMessage).filter(AiMessage.conversation_id == c.id).delete(synchronize_session=False)
        s.delete(c)
        s.commit()
    return {"ok": True}


class FeedbackIn(BaseModel):
    value: int = Field(ge=-1, le=1)  # 1 👍, -1 👎, 0 = take it back
    note: str = Field("", max_length=500)


@router.post("/api/assistant/messages/{mid}/feedback")
def assistant_feedback(mid: int, body: FeedbackIn, request: Request):
    ctx = _ctx(request)
    with SessionLocal() as s:
        m = s.get(AiMessage, mid)
        if m is None or m.role != "assistant":
            raise HTTPException(404, "This answer does not exist.")
        _conv(s, ctx, m.conversation_id)
        m.feedback = body.value or None
        row = s.query(AiFeedback).filter(AiFeedback.message_id == mid).first()
        if body.value == 0:
            if row:
                s.delete(row)
        else:
            if row is None:
                row = AiFeedback(message_id=mid, who=ctx.key, created_at=utcnow())
                s.add(row)
            row.value, row.note = body.value, body.note.strip()[:500] or None
        s.commit()
    return {"ok": True}


class AdminIn(BaseModel):
    monthly_cap_usd: float = Field(ge=0, le=100000)


def _admin_view() -> dict:
    month = _today()[:7]
    with CoreSession() as s:
        rows = (s.query(AiUsage.tenant_id, func.sum(AiUsage.questions), func.sum(AiUsage.cost_usd))
                .filter(AiUsage.day.like(month + "%")).group_by(AiUsage.tenant_id).all())
        names = {a.tenant_id: a.name for a in s.query(accounts.Account).filter(accounts.Account.tenant_id.in_([r[0] for r in rows]))} if rows else {}
    by = sorted(({"tenant_id": t, "name": "You (owner)" if t == tenant.OWNER else names.get(t) or f"Account {t}",
                  "questions": int(q or 0), "cost_usd": round(float(c or 0), 4)} for t, q, c in rows), key=lambda r: -r["cost_usd"])
    return {**config(), "month": month, "month_spend_usd": round(sum(r["cost_usd"] for r in by), 4),
            "customers_spend_usd": round(month_spend(customers_only=True), 4),
            "month_questions": sum(r["questions"] for r in by), "by_account": by[:30], "model": MODEL, "effort": EFFORT,
            "key_set": bool(_api_key()), "available": available(), "prompt_version": PROMPT_VERSION}


@router.get("/api/admin/assistant")
def admin_assistant():
    return _admin_view()


@router.post("/api/admin/assistant")
def admin_assistant_save(body: AdminIn):
    with tenant.use(tenant.OWNER):
        set_setting(CFG_KEY, json.dumps({"monthly_cap_usd": round(body.monthly_cap_usd, 2)}))
    return _admin_view()
