"""Threads cross-posting (Meta Threads API, free): the same public Short as a Threads video post.

Flow: start(cid) creates a media container from the signed video link; post_due() (run every ~10 minutes) polls the
container and publishes it when FINISHED. State lives in Clip.meta_result under the keys threads_container /
threads_at / threads / threads_error, merged next to the Instagram / Facebook keys (never overwriting them).
Standalone: nothing here touches YouTube, and post_due never raises.
"""
import json
import logging
import re
from datetime import datetime, timedelta

import httpx

from . import meta
from .crypto import decrypt, encrypt
from .db import Clip, Project, SessionLocal, get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
API = "https://graph.threads.net/v1.0"
ROOT = "https://graph.threads.net"
WAIT = timedelta(hours=2)  # a container that is not ready by then has failed
PER_RUN = 2
THREADS_PER_DAY = 8
REFRESH_DAYS = 30
TEXT_MAX = 500
TOPICS = (("biryani", "#biryani"), ("dosa", "#dosa"), ("idli", "#idli"), ("pizza", "#pizza"), ("burger", "#burger"),
          ("momo", "#momos"), ("chaat", "#chaat"), ("pani puri", "#panipuri"), ("golgappa", "#panipuri"),
          ("vada pav", "#vadapav"), ("noodles", "#noodles"), ("thali", "#thali"), ("paneer", "#paneer"),
          ("chicken", "#chicken"), ("sweet", "#dessert"), ("dessert", "#dessert"), ("ice cream", "#icecream"),
          ("street food", "#streetfood"), ("recipe", "#recipe"), ("food", "#streetfood"))


def _token() -> str:
    try:
        raw = get_setting("threads_token")
        return decrypt(raw) if raw else ""
    except Exception:  # noqa: BLE001
        return ""


def _cfg() -> dict:
    try:
        return json.loads(get_setting("threads_cfg") or "{}") or {}
    except ValueError:
        return {}


def _age_days(cfg: dict | None = None):
    cfg = cfg if cfg is not None else _cfg()
    if not cfg.get("token_at"):
        return None
    return (utcnow() - meta._when(cfg["token_at"])).total_seconds() / 86400


def _pending(res) -> bool:
    res = res or {}
    return bool(res.get("threads_container")) and not res.get("threads") and not res.get("threads_error")


def status() -> dict:
    cfg = _cfg()
    with SessionLocal() as s:
        rows = s.query(Clip.meta_result).filter(Clip.meta_result.isnot(None)).all()
    age = _age_days(cfg)
    return {"connected": bool(_token() and cfg.get("user_id")), "username": cfg.get("username"),
            "on": get_setting("threads_on") != "0", "error": get_setting("threads_error") or "",
            "pending": sum(1 for (r,) in rows if _pending(r)),
            "token_age_days": None if age is None else round(age, 1)}


def wants_file(c: Clip, p: Project | None, now) -> bool:
    """Threads is connected and will still post this Short: the server keeps its copy (the PC may be off later).
    Cheap (settings only), called for every clip by the archive."""
    res = c.meta_result or {}
    if any(k in res for k in ("threads_container", "threads", "threads_error")):
        return False
    if not get_setting("threads_token") or get_setting("threads_on") == "0" or get_setting("threads_error"):
        return False
    if c.aspect != "9:16" or not p or p.mode not in meta.CROSSPOST_MODES:
        return False
    from .archive import CROSSPOST_WAIT

    return meta.public_since(c) >= now - CROSSPOST_WAIT  # a scheduled Short counts from when it goes public


def _err(r) -> str:
    e = r.get("error") if isinstance(r, dict) else None
    if e:
        return (e.get("message") if isinstance(e, dict) else str(e) or "")[:200] or "unknown error"
    return ""


def setup(token: str) -> dict:
    token = (token or "").strip()
    if not token:
        raise ValueError("Paste the Threads access token first.")
    try:
        r = httpx.get(f"{API}/me", params={"fields": "id,username", "access_token": token}, timeout=30).json()
    except Exception as e:  # noqa: BLE001
        raise ValueError("Could not reach Threads: " + str(e)[:120])
    if _err(r) or not r.get("id"):
        raise ValueError("Threads did not accept this token: " + (_err(r) or "no account returned"))
    tok = token
    try:  # optional: a long-lived token when the app secret is known
        _aid, sec = meta.app_creds()
        if sec:
            x = httpx.get(f"{ROOT}/access_token", params={"grant_type": "th_exchange_token", "client_secret": sec,
                                                          "access_token": token}, timeout=30).json()
            if x.get("access_token"):
                tok = x["access_token"]
    except Exception:  # noqa: BLE001
        pass
    set_setting("threads_token", encrypt(tok))
    set_setting("threads_cfg", json.dumps({"user_id": str(r["id"]), "username": r.get("username"),
                                           "token_at": utcnow().isoformat() + "Z"}))
    set_setting("threads_on", "1")
    set_setting("threads_error", "")
    return status()


def disconnect():
    for k in ("threads_token", "threads_cfg", "threads_error"):
        set_setting(k, "")


def toggle() -> dict:
    set_setting("threads_on", "1" if get_setting("threads_on") == "0" else "0")
    return status()


def caption(c: Clip) -> str:
    title = re.sub(r"#shorts?\b", "", c.title or "", flags=re.I)
    title = re.sub(r"\s+", " ", title).strip()
    low = title.lower()
    tag = next((t for k, t in TOPICS if k in low), "")
    if tag and tag in low.replace(" ", ""):
        tag = ""
    from . import socials
    from .music import short_credit

    tail = "\n".join(x for x in (tag, short_credit(getattr(c, "music", None)),  # hashtag, background track credit,
                                 socials.caption_line("threads")) if x)  # the other accounts
    if tail:
        return (title[:TEXT_MAX - len(tail) - 1].rstrip() + "\n" + tail)[:TEXT_MAX]
    return title[:TEXT_MAX]


def _tell(text: str):
    try:
        from .telegram import notify

        notify(text)
    except Exception:  # noqa: BLE001
        pass


def _fail_token(msg: str):
    low = (msg or "").lower()
    if "access token" in low or "expired" in low or "oauth" in low or "error validating" in low or "invalid token" in low:
        if not get_setting("threads_error"):
            set_setting("threads_error", "Threads refused the login (" + msg[:120] + "). Connect Threads again.")
            _tell("⚠️ Threads: the login stopped working. Connect Threads again.")


def _merge(cid: int, **kv):
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        out = dict(c.meta_result or {})
        out.update(kv)
        c.meta_result = out  # a new dict: SQLAlchemy sees the change
        s.commit()
        return c.title or ""


def start(cid: int) -> dict:
    st = status()
    if not (st["connected"] and st["on"]):
        return {"skipped": "not connected"}
    from . import archive
    from .config import BASE_URL

    cfg, tok = _cfg(), _token()
    with SessionLocal() as s:
        c = s.get(Clip, cid)
        p = s.get(Project, c.project_id) if c else None
        if not c or not p or c.aspect != "9:16" or p.mode not in meta.CROSSPOST_MODES:
            return {"skipped": "not a Short / not allowed for this source"}
        if any(k in (c.meta_result or {}) for k in ("threads_container", "threads", "threads_error")):
            return {"skipped": "already done"}
        if not meta.is_public(c):
            return {"skipped": "not public on YouTube yet"}
        if not archive.on_server(c):
            return {"skipped": "the video is on the PC only"}
        text, url = caption(c), meta.public_url(cid, BASE_URL)
    try:
        r = httpx.post(f"{API}/{cfg['user_id']}/threads", data={"media_type": "VIDEO", "video_url": url, "text": text,
                                                                 "access_token": tok}, timeout=60).json()
        if _err(r) or not r.get("id"):
            raise RuntimeError(_err(r) or "no container returned")
    except Exception as e:  # noqa: BLE001
        _fail_token(str(e))
        _merge(cid, threads_error=str(e)[:200])
        return {"error": str(e)[:200]}
    at = utcnow().isoformat() + "Z"
    _merge(cid, threads_container=r["id"], threads_at=at)
    return {"container": r["id"]}


def finish_due() -> dict:
    done = {"published": 0, "failed": 0, "waiting": 0}
    st = status()
    if not (st["connected"] and st["on"]):
        return done
    cfg, tok = _cfg(), _token()
    with SessionLocal() as s:
        pend = [(c.id, dict(c.meta_result or {})) for c in s.query(Clip).filter(Clip.meta_result.isnot(None)).all()
                if _pending(c.meta_result)]
    for cid, res in pend:
        cont = res["threads_container"]
        try:
            stt = httpx.get(f"{API}/{cont}", params={"fields": "status,error_message", "access_token": tok}, timeout=30).json()
            if _err(stt):
                raise RuntimeError(_err(stt))
            code = stt.get("status")
            if code == "FINISHED":
                pub = httpx.post(f"{API}/{cfg['user_id']}/threads_publish", data={"creation_id": cont, "access_token": tok},
                                 timeout=60).json()
                if _err(pub) or not pub.get("id"):
                    raise RuntimeError(_err(pub) or "no post id returned")
                title = _merge(cid, threads=pub["id"])
                done["published"] += 1
                try:
                    from .telegram import esc

                    title = esc(title)
                except Exception:  # noqa: BLE001
                    pass
                _tell(f"🧵 Also posted to Threads: <b>{title}</b>")
            elif code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Threads could not process the video ({code}) " + str(stt.get("error_message") or "")[:100])
            elif utcnow() - meta._when(res.get("threads_at")) > WAIT:
                raise RuntimeError("Threads did not finish the video within 2 hours")
            else:
                done["waiting"] += 1
        except Exception as e:  # noqa: BLE001
            _merge(cid, threads_error=str(e)[:200])
            _fail_token(str(e))
            done["failed"] += 1
    return done


def refresh_token_due() -> dict:
    cfg = _cfg()
    age = _age_days(cfg)
    if not _token() or age is None or age < REFRESH_DAYS:
        return {"refreshed": False}
    try:
        r = httpx.get(f"{ROOT}/refresh_access_token", params={"grant_type": "th_refresh_token", "access_token": _token()},
                      timeout=30).json()
        if _err(r) or not r.get("access_token"):
            raise RuntimeError(_err(r) or "no token returned")
        set_setting("threads_token", encrypt(r["access_token"]))
        cfg["token_at"] = utcnow().isoformat() + "Z"
        set_setting("threads_cfg", json.dumps(cfg))
        return {"refreshed": True}
    except Exception as e:  # noqa: BLE001
        _fail_token(str(e))
        return {"refreshed": False, "error": str(e)[:200]}


def post_due() -> dict:
    done = {"refreshed": False, "published": 0, "started": 0}
    try:
        st = status()
        if not (st["connected"] and st["on"]):
            return done
        done["refreshed"] = refresh_token_due().get("refreshed", False)
        done["published"] = finish_due().get("published", 0)
        if get_setting("threads_error"):
            return done
        now = utcnow()
        with SessionLocal() as s:
            used = 0
            for (r,) in s.query(Clip.meta_result).filter(Clip.meta_result.isnot(None)).all():
                if (r or {}).get("threads_at") and now - meta._when(r["threads_at"]) < timedelta(hours=24):
                    used += 1
            rows = s.query(Clip).filter(Clip.status == "uploaded", Clip.youtube_id.isnot(None), Clip.removed_at.is_(None),
                                        Clip.aspect == "9:16").all()
            ids = {c.project_id for c in rows}
            projects = {p.id: p for p in s.query(Project).filter(Project.id.in_(ids))} if ids else {}
            from . import archive

            todo = []
            for c in rows:
                p, res = projects.get(c.project_id), c.meta_result or {}
                if p and p.mode in meta.CROSSPOST_MODES and meta.is_public(c, now) \
                        and not any(k in res for k in ("threads_container", "threads", "threads_error")) \
                        and (meta.backfill_on() or meta.public_since(c) >= now - archive.CROSSPOST_WAIT) \
                        and archive.on_server(c):  # older Shorts only with the same switch as Instagram's
                    todo.append((meta.public_since(c), c.id))
        todo.sort(reverse=True)
        for _when_, cid in todo[:min(PER_RUN, max(0, THREADS_PER_DAY - used))]:
            out = start(cid)
            if "container" in out:
                done["started"] += 1
    except Exception as e:  # noqa: BLE001
        log.warning("threads post_due: %s", e)
        done["error"] = str(e)[:200]
    return done
