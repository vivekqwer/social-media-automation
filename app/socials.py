"""Links to the channel's other social accounts in every video text (the owner's wish, 2026-12-11).

YouTube description, Instagram / Facebook caption and Threads post each get a short "Follow" block with the OTHER
accounts (never a link to the platform itself). Setting "social_links" {youtube, instagram, facebook, threads} per account
(My channels -> Social links); the owner's own copy starts with Foodfallen's four accounts, other accounts with none."""
import json
import re

from .db import get_setting, set_setting

KEY = "social_links"
PLATFORMS = ("youtube", "instagram", "facebook", "threads")
NAMES = {"youtube": "YouTube", "instagram": "Instagram", "facebook": "Facebook", "threads": "Threads"}
OWNER_DEFAULT = {
    "youtube": "https://www.youtube.com/@Foodfallen",
    "instagram": "https://www.instagram.com/rajif_ood",
    "facebook": "https://www.facebook.com/foodfallen",
    "threads": "https://www.threads.com/@rajif_ood",
}
HEAD = "Follow us everywhere:"
BLOCK_RE = re.compile(r"\n*" + re.escape(HEAD) + r"\n(?:(?:YouTube|Instagram|Facebook|Threads): \S+\n?)+")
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
            raise ValueError(f"{NAMES[k]}: that is not a web address")
        out[k] = u
    set_setting(KEY, json.dumps(out))
    return out


def _short(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url).rstrip("/")


def lines(skip: str, short: bool = False) -> list[str]:
    """'Name: link' for every other account that is filled in."""
    ls = links()
    return [f"{NAMES[k]}: {_short(ls[k]) if short else ls[k]}" for k in PLATFORMS if k != skip and ls.get(k)]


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
    if b:
        head = _cut(head, DESC_MAX - len(b.encode()) - 2)
        head = head + ("\n\n" if head.strip() else "") + b
    return _cut(head + (mark + tail if tail is not None else ""), DESC_MAX).rstrip()


def caption_line(skip: str) -> str:
    """One line for a short post (Instagram / Facebook caption, Threads)."""
    ls = lines(skip, short=True)
    return ("Follow: " + " | ".join(ls)) if ls else ""


def status() -> dict:
    return {"links": links(), "platforms": [{"key": k, "name": NAMES[k]} for k in PLATFORMS]}
