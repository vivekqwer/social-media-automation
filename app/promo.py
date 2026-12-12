"""Promo Reels (the owner's wish, 2026-12-12): the Super Admin uploads a promo Reel for Raji Studio's own Instagram
(e.g. rajis_tudio), picks the account and the time, and the server posts it by itself — no browser, no laptop.

Only the owner's copy (tenant.OWNER), only the Super Admin (/api/admin/promo...). The Instagram account is one of the
Pages + Instagram accounts already found when Instagram + Facebook was connected (meta_pages, Page tokens encrypted):
the promo account must be linked to a Facebook Page of the same Facebook login, and the login must include it.

How it runs (job every 10 minutes): a Reel whose time has come gets an Instagram "container" (Instagram fetches the
file from a signed, short-lived link /promo-media/...); a later run publishes it when Instagram has finished. Every
step is kept in the setting "promo_reels"; never posted twice (a published Reel keeps its Instagram id). One new post
per run. Errors are written on the Reel (and told once through the owner's alerts), never retried blindly: a failed
Reel waits for "Try again".

Limits that the owner reads in the card: Instagram's API cannot set the "AI info" label, so a Reel showing a photoreal
AI person must be posted from the Instagram app instead.
"""
import hashlib
import hmac
import html
import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx

from . import tenant
from .config import BASE_DATA_DIR, BASE_URL
from .db import get_setting, set_setting, utcnow

log = logging.getLogger(__name__)
KEY = "promo_reels"
GRAPH = "https://graph.facebook.com/v21.0"
MAX_BYTES = 45 * 1024 * 1024  # under the server's 50 MB cap for uploads (app/main.py); promo Reels are a few MB
MAX_CAPTION = 2200  # Instagram's caption limit
MAX_ITEMS = 60
IG_WAIT = timedelta(hours=2)
IST = timezone(timedelta(hours=5, minutes=30))
ID_RE = re.compile(r"^[a-f0-9]{12}$")
_LOCK = threading.RLock()  # every read-change-write of the list (dashboard and job never overwrite each other)


def folder():
    f = BASE_DATA_DIR / "promo"
    f.mkdir(parents=True, exist_ok=True)
    return f


def _load() -> list[dict]:
    with tenant.use(tenant.OWNER):
        try:
            v = json.loads(get_setting(KEY) or "[]")
            return v if isinstance(v, list) else []
        except ValueError:
            return []


def _store(items: list[dict]) -> None:
    with tenant.use(tenant.OWNER):
        set_setting(KEY, json.dumps(items[-MAX_ITEMS:]))


def accounts() -> list[dict]:
    """Instagram accounts the connected Facebook login can post to (Page id, Page name, @username)."""
    from . import meta

    with tenant.use(tenant.OWNER):
        return [{"page_id": pid, "page": p.get("name"), "instagram": p.get("ig_username")}
                for pid, p in meta._pages().items() if p.get("ig_id") and p.get("token")]


def _page(pid: str) -> dict | None:
    from . import meta

    with tenant.use(tenant.OWNER):
        p = meta._pages().get(str(pid))
    return p if p and p.get("ig_id") and p.get("token") else None


def _parse_when(when: str) -> datetime:
    """'2026-12-13T19:30' as India time (what the dashboard's picker sends) -> naive UTC."""
    try:
        dt = datetime.fromisoformat(str(when).strip()[:16])
    except ValueError:
        raise ValueError("Pick a date and time")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def status() -> dict:
    items = _load()
    out = []
    for it in reversed(items):
        at = datetime.fromisoformat(it["at"]) if it.get("at") else None
        out.append({**{k: it.get(k) for k in ("id", "caption", "page_id", "instagram", "state", "error", "ig_media", "permalink",
                                                   "name", "size")},
                    "at_ist": at.replace(tzinfo=timezone.utc).astimezone(IST).strftime("%Y-%m-%d %H:%M") if at else ""})
    return {"items": out, "accounts": accounts(), "max_mb": MAX_BYTES // (1024 * 1024)}


def add(data: bytes, name: str, caption: str, when: str, page_id: str) -> dict:
    if not data or len(data) > MAX_BYTES:
        raise ValueError(f"The video must be an MP4 file of at most {MAX_BYTES // (1024 * 1024)} MB")
    if data[4:8] != b"ftyp":
        raise ValueError("This is not an MP4 video")
    caption = str(caption or "").replace("\r\n", "\n").strip()
    if len(caption) > MAX_CAPTION:
        raise ValueError(f"The caption is too long (Instagram allows {MAX_CAPTION} characters)")
    p = _page(page_id)
    if not p:
        raise ValueError("Pick one of the Instagram accounts (connect Instagram + Facebook first)")
    at = _parse_when(when)
    if at < utcnow() - timedelta(minutes=5):
        raise ValueError("That time has already gone by")
    with _LOCK:
        return _add(data, name, caption, at, page_id, p)


def _add(data, name, caption, at, page_id, p) -> dict:
    items = _load()
    if sum(1 for i in items if i.get("state") in ("waiting", "container")) >= 30:
        raise ValueError("30 Reels are already waiting")
    pid = uuid.uuid4().hex[:12]
    (folder() / f"{pid}.mp4").write_bytes(data)
    items.append({"id": pid, "name": str(name or "")[:80], "size": len(data), "caption": caption, "page_id": str(page_id),
                  "instagram": p.get("ig_username"), "at": at.isoformat(), "state": "waiting", "error": ""})
    _store(items)
    return status()


def _edit(pid: str, fn) -> dict:
    with _LOCK:
        return _edit_locked(pid, fn)


def _edit_locked(pid: str, fn) -> dict:
    items = _load()
    for it in items:
        if it.get("id") == pid:
            fn(it)
            _store(items)
            return status()
    raise ValueError("This Reel is no longer in the list")


def remove(pid: str) -> dict:
    with _LOCK:
        return _remove(pid)


def _remove(pid: str) -> dict:
    items = _load()
    it = next((i for i in items if i.get("id") == pid), None)
    if not it:
        raise ValueError("This Reel is no longer in the list")
    if it.get("state") == "container":
        raise ValueError("Instagram is processing this Reel right now — wait a few minutes")
    _store([i for i in items if i.get("id") != pid])
    if ID_RE.match(pid):
        (folder() / f"{pid}.mp4").unlink(missing_ok=True)
    return status()


def retry(pid: str) -> dict:
    def go(it):
        if it.get("state") != "failed":
            raise ValueError("Only a Reel that failed can be tried again")
        if it.get("container") and _published(it):  # Instagram already put it up: posted, never a second copy
            it.update(state="posted", error="")
            (folder() / f"{pid}.mp4").unlink(missing_ok=True)
            return
        if not (folder() / f"{pid}.mp4").exists():
            raise ValueError("The video file is gone — delete this Reel and upload it again")
        it.update(state="waiting", error="", container=None)
        if datetime.fromisoformat(it["at"]) < utcnow():
            it["at"] = utcnow().isoformat()
    return _edit(pid, go)


def _container_status(it: dict) -> str:
    p = _page(it.get("page_id"))
    if not p or not it.get("container"):
        return ""
    try:
        st = httpx.get(f"{GRAPH}/{it['container']}", params={"fields": "status_code", "access_token": p["token"]}, timeout=30).json()
        return str(st.get("status_code") or "")
    except Exception:  # noqa: BLE001
        return ""


def _published(it: dict) -> bool:
    """Instagram already put this container up (a publish whose answer was lost, or a crash before it was saved)."""
    return _container_status(it) == "PUBLISHED"


def _sig(pid: str, exp: int) -> str:
    from .auth import _secret

    return hmac.new(_secret(), f"promo:{pid}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


def public_url(pid: str, minutes: int = 180) -> str:
    exp = int(time.time()) + minutes * 60
    return f"{BASE_URL}/promo-media/{pid}/{exp}/{_sig(pid, exp)}.mp4"


def file_for_link(pid: str, exp: int, sig: str):
    if not ID_RE.match(pid or "") or exp < time.time() or not hmac.compare_digest(str(sig), _sig(pid, exp)):
        return None
    f = folder() / f"{pid}.mp4"
    return f if f.exists() else None


def _tell(text: str) -> None:
    try:
        from .telegram import notify

        with tenant.use(tenant.OWNER):
            notify(html.escape(text))  # Telegram reads HTML: a '<' or '&' in Meta's words must not lose the message
    except Exception:  # noqa: BLE001
        log.info("promo: %s", text)


def due() -> dict:
    """Every 10 minutes: publish finished containers, then start at most one Reel whose time has come."""
    items, done, started, now = _load(), 0, 0, utcnow()
    touched = set()
    for it in items:
        if it.get("state") != "container":
            continue
        p = _page(it.get("page_id"))
        try:
            if not p:
                raise RuntimeError("the Instagram account is no longer connected")
            st = httpx.get(f"{GRAPH}/{it['container']}", params={"fields": "status_code", "access_token": p["token"]}, timeout=30).json()
            if "error" in st:
                raise RuntimeError(st["error"].get("message", "")[:200])
            code = st.get("status_code")
            if code == "PUBLISHED":  # published earlier, the answer was lost: posted, never again
                it.update(state="posted", posted_at=now.isoformat())
                (folder() / f"{it['id']}.mp4").unlink(missing_ok=True)
                done += 1
            elif code == "FINISHED":
                pub = httpx.post(f"{GRAPH}/{p['ig_id']}/media_publish", data={"creation_id": it["container"],
                                                                            "access_token": p["token"]}, timeout=60).json()
                if "error" in pub or not pub.get("id"):
                    if _published(it):
                        pub = {"id": ""}
                    else:
                        raise RuntimeError((pub.get("error") or {}).get("message", "Instagram did not confirm the post")[:200])
                it.update(state="posted", ig_media=pub["id"], posted_at=now.isoformat())
                try:
                    if not pub["id"]:
                        raise RuntimeError("no id")
                    pl = httpx.get(f"{GRAPH}/{pub['id']}", params={"fields": "permalink", "access_token": p["token"]}, timeout=20).json()
                    it["permalink"] = pl.get("permalink") or ""
                except Exception:  # noqa: BLE001
                    pass
                (folder() / f"{it['id']}.mp4").unlink(missing_ok=True)  # posted: the server's copy is not needed any more
                done += 1
                _tell(f"Promo Reel posted on Instagram @{it.get('instagram') or ''}. {it.get('permalink') or ''}".strip())
            elif code in ("ERROR", "EXPIRED"):
                raise RuntimeError(f"Instagram could not process the video ({code})")
            elif now - datetime.fromisoformat(it.get("container_at") or now.isoformat()) > IG_WAIT:
                raise RuntimeError("Instagram did not finish the video within 2 hours")
        except Exception as e:  # noqa: BLE001
            if it.get("container") and _published(it):  # e.g. the publish call timed out after Instagram put it up
                it.update(state="posted", posted_at=now.isoformat())
                (folder() / f"{it['id']}.mp4").unlink(missing_ok=True)
            else:
                it.update(state="failed", error=str(e)[:200])
                _tell(f"Promo Reel for @{it.get('instagram') or ''} failed: {str(e)[:150]}")
        touched.add(it["id"])
    for it in sorted((i for i in items if i.get("state") == "waiting"), key=lambda i: i.get("at") or ""):
        if started or datetime.fromisoformat(it["at"]) > now:
            break
        p = _page(it.get("page_id"))
        try:
            if not p:
                raise RuntimeError("the Instagram account is no longer connected")
            if not (folder() / f"{it['id']}.mp4").exists():
                raise RuntimeError("the video file is gone")
            r = httpx.post(f"{GRAPH}/{p['ig_id']}/media", data={"media_type": "REELS", "video_url": public_url(it["id"]),
                                                               "caption": it.get("caption") or "", "share_to_feed": "true",
                                                               "access_token": p["token"]}, timeout=60).json()
            if "error" in r:
                raise RuntimeError(r["error"].get("message", "")[:200])
            it.update(state="container", container=r["id"], container_at=now.isoformat())
            started += 1
        except Exception as e:  # noqa: BLE001
            it.update(state="failed", error=str(e)[:200])
            _tell(f"Promo Reel for @{it.get('instagram') or ''} failed: {str(e)[:150]}")
        touched.add(it["id"])
    if touched:  # saved on a fresh read: a Reel added or deleted meanwhile is kept as it is
        mine = {i["id"]: i for i in items if i["id"] in touched}
        with _LOCK:
            _store([mine.get(i.get("id"), i) for i in _load()])
    return {"posted": done, "started": started}
