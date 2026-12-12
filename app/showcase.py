"""Public video pages (the owner's wish, 2026-12-12): every public Short of the owner's channels gets its own page on
the website — /videos (newest first) and /videos/<youtube id> — with the YouTube player, the credit lines, links to
the channel's other accounts and a "made with Raji Studio" call to action. /sitemap.xml lists them for Google; /robots.txt
points to it. Owner's copy only (tenant.OWNER), public videos only, nothing a customer owns is ever shown.
Switch: setting "showcase_on" in the owner's copy ("1" default on, "0" off: the pages answer 404)."""
import html
import json
import re

from . import tenant
from .config import BASE_URL
from .db import Clip, SessionLocal, VideoStat, get_setting

KEY = "showcase_on"
PER_PAGE = 48
ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,20}$")
CSS = """*{box-sizing:border-box}body{margin:0;font:16px/1.6 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#f2f0ff;
background:radial-gradient(ellipse at top,#241a5c 0,#0d0b1f 60%) fixed}a{color:#ffcc00}.wrap{max-width:1100px;margin:0 auto;padding:0 18px}
header{display:flex;justify-content:space-between;align-items:center;padding:14px 0;gap:10px}.brand{display:flex;gap:10px;align-items:center;
color:#fff;text-decoration:none;font-weight:800;font-size:19px}.brand img{width:36px;height:36px;border-radius:50%}
.btn{display:inline-block;padding:11px 18px;border-radius:999px;font-weight:700;text-decoration:none;color:#fff;
background:linear-gradient(135deg,#5b5bf0,#d6337f)}h1{font-size:clamp(24px,4vw,38px);line-height:1.2;margin:18px 0 8px}
.mut{color:#b4aed6}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(170px,1fr));gap:14px;margin:20px 0}
.v{display:block;text-decoration:none;color:#f2f0ff;background:rgba(255,255,255,.05);border:1px solid rgba(255,255,255,.1);
border-radius:14px;overflow:hidden;transition:transform .2s}.v:hover{transform:translateY(-4px)}.v img{display:block;width:100%;
aspect-ratio:9/16;object-fit:cover;background:#000}.v span{display:block;padding:8px 10px;font-size:14px;line-height:1.35}
.player{max-width:380px;margin:18px auto;border-radius:18px;overflow:hidden;border:1px solid rgba(255,255,255,.12)}
.player iframe{display:block;width:100%;aspect-ratio:9/16;border:0}.box{background:rgba(255,255,255,.05);border:1px solid
rgba(255,255,255,.1);border-radius:16px;padding:16px 18px;margin:16px 0;white-space:pre-line;overflow-wrap:anywhere}
.links{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}.links a{padding:8px 14px;border-radius:999px;border:1px solid
rgba(255,255,255,.2);text-decoration:none;color:#fff}.cta{text-align:center;margin:30px 0;padding:26px;border-radius:20px;
background:linear-gradient(135deg,rgba(91,91,240,.35),rgba(214,51,127,.35))}footer{color:#b4aed6;font-size:14px;padding:26px 0}"""


def on() -> bool:
    with tenant.use(tenant.OWNER):
        return get_setting(KEY) != "0"


def _e(s) -> str:
    return html.escape(str(s or ""), quote=True)


def _links() -> list[tuple[str, str]]:
    try:
        from . import socials

        with tenant.use(tenant.OWNER):
            ls = socials.links()
        return [(socials.LABELS[k].replace(" (second account)", ""), ls[k]) for k in socials.PLATFORMS if ls.get(k)]
    except Exception:  # noqa: BLE001
        return []


def videos(limit: int = PER_PAGE, offset: int = 0) -> list[dict]:
    with tenant.use(tenant.OWNER), SessionLocal() as s:
        q = (s.query(VideoStat).filter(VideoStat.privacy == "public")
             .order_by(VideoStat.published_at.desc().nullslast(), VideoStat.video_id).offset(offset).limit(limit))
        return [{"id": v.video_id, "title": v.title or "", "published": v.published_at, "views": v.views or 0} for v in q]


def one(vid: str) -> dict | None:
    if not ID_RE.match(vid or ""):
        return None
    with tenant.use(tenant.OWNER), SessionLocal() as s:
        v = s.get(VideoStat, vid)
        if not v or v.privacy != "public":
            return None
        c = s.query(Clip).filter(Clip.youtube_id == vid).order_by(Clip.id.desc()).first()
        desc = (c.description or "") if c else ""
        return {"id": vid, "title": v.title or "", "published": v.published_at, "views": v.views or 0, "desc": desc}


def _credit(desc: str) -> str:
    """Only the credit / source / licence lines and the music credit of the video's description (never the whole text)."""
    keep = [ln.strip() for ln in desc.split("--- Original description ---")[0].splitlines()
            if re.match(r"^(Original video|Credit|Source|License|Licence|Music|Story|Photos?|Footage)\b", ln.strip(), re.I)]
    return "\n".join(keep)[:900]


def _page(title: str, desc: str, canon: str, body: str, extra_head: str = "") -> str:
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="p:domain_verify" content="dd6d58c1bb12e903b464a25975ecfb11"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{_e(title)}</title><meta name="description" content="{_e(desc[:300])}"><link rel="canonical" href="{_e(canon)}">'
            f'<link rel="icon" href="/favicon.ico" sizes="any"><meta property="og:title" content="{_e(title)}">'
            f'<meta property="og:description" content="{_e(desc[:300])}">{extra_head}<style>{CSS}</style></head><body><div class="wrap">'
            f'<header><a class="brand" href="/welcome"><img src="/logo-64.png" alt="">Raji Studio</a>'
            f'<a class="btn" href="/register">Start free trial</a></header>{body}'
            f'<footer>Shorts made and uploaded automatically with <a href="/welcome">Raji Studio</a>. Every Short credits '
            f'its creator. · <a href="/videos">All videos</a> · <a href="/privacy">Privacy</a></footer></div></body></html>')


def _links_html() -> str:
    ls = _links()
    return ('<div class="links">' + "".join(f'<a href="{_e(u)}" rel="noopener" target="_blank">{_e(n)}</a>' for n, u in ls) + "</div>") if ls else ""


def list_page(page: int = 1) -> str:
    page = max(1, min(page, 50))
    vs = videos(PER_PAGE + 1, (page - 1) * PER_PAGE)
    more, vs = len(vs) > PER_PAGE, vs[:PER_PAGE]
    cards = "".join(f'<a class="v" href="/videos/{_e(v["id"])}"><img src="https://i.ytimg.com/vi/{_e(v["id"])}/hqdefault.jpg" '
                    f'alt="" loading="lazy"><span>{_e(v["title"][:90])}</span></a>' for v in vs)
    nav = ""
    if page > 1:
        nav += f'<a href="/videos?page={page - 1}">← Newer</a> '
    if more:
        nav += f'<a href="/videos?page={page + 1}">Older →</a>'
    body = (f'<h1>Food Shorts — made on autopilot</h1><p class="mut">Indian street food and easy recipes. Every one of these '
            f'Shorts was found, cut, credited and uploaded by Raji Studio by itself.</p>{_links_html()}'
            f'<div class="grid">{cards or "<p class=mut>No videos yet.</p>"}</div><p>{nav}</p>'
            f'<div class="cta"><h2>Want this for your channel?</h2><p class="mut">7-day free trial, no card needed.</p>'
            f'<a class="btn" href="/register">Start free trial</a></div>')
    canon = f"{BASE_URL}/videos" + (f"?page={page}" if page > 1 else "")
    return _page("Food Shorts made on autopilot — Raji Studio", "Indian street food and recipe Shorts, found, credited and uploaded "
                 "automatically by Raji Studio.", canon, body)


def video_page(vid: str) -> str | None:
    v = one(vid)
    if not v:
        return None
    credit = _credit(v["desc"])
    ld = {"@context": "https://schema.org", "@type": "VideoObject", "name": v["title"][:200],
          "description": (credit or v["title"])[:300], "thumbnailUrl": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
          "embedUrl": f"https://www.youtube-nocookie.com/embed/{vid}", "url": f"{BASE_URL}/videos/{vid}"}
    if v["published"]:
        ld["uploadDate"] = v["published"].isoformat() + "Z"
    head = ('<script type="application/ld+json">' + json.dumps(ld).replace("<", "\\u003c") + "</script>"
            f'<meta property="og:image" content="https://i.ytimg.com/vi/{_e(vid)}/hqdefault.jpg">')
    body = (f'<h1>{_e(v["title"])}</h1><div class="player"><iframe src="https://www.youtube-nocookie.com/embed/{_e(vid)}" '
            f'title="{_e(v["title"])}" allow="encrypted-media; picture-in-picture" referrerpolicy="strict-origin-when-cross-origin" allowfullscreen loading="lazy"></iframe></div>'
            f'<p style="text-align:center"><a href="https://www.youtube.com/shorts/{_e(vid)}" rel="noopener" target="_blank">'
            f'Watch on YouTube</a></p>{_links_html()}'
            + (f'<div class="box">{_e(credit)}</div>' if credit else "")
            + '<div class="cta"><h2>This Short was made by itself</h2><p class="mut">Raji Studio found the video, cut the best '
              'moment, wrote the title and uploaded it — with the creator\'s credit. 7-day free trial, no card needed.</p>'
              '<a class="btn" href="/register">Start free trial</a></div><p><a href="/videos">← More Shorts</a></p>')
    return _page(f'{v["title"][:90]} — Raji Studio', (credit.replace("\n", " ") or v["title"])[:300], f"{BASE_URL}/videos/{vid}",
                 body, head)


def sitemap() -> str:
    urls = [f"{BASE_URL}/welcome", f"{BASE_URL}/about", f"{BASE_URL}/videos"]
    if on():
        urls += [f"{BASE_URL}/videos/{v['id']}" for v in videos(5000, 0)]
    else:
        urls = urls[:2]
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            + "".join(f"<url><loc>{html.escape(u)}</loc></url>\n" for u in urls) + "</urlset>\n")


def robots() -> str:
    return ("User-agent: *\nAllow: /welcome\nAllow: /about\nAllow: /videos\nAllow: /privacy\nAllow: /terms\n"
            "Disallow: /api/\nDisallow: /helper/\n" f"Sitemap: {BASE_URL}/sitemap.xml\n")


def rss(limit: int = 50) -> str:
    """RSS feed of the newest public Shorts (/feed.xml) for Pinterest's "auto-publish from RSS": Pinterest reads it about
    once a day and makes a Pin of each new item — the Short's tall YouTube picture, its title, a few words of credit and a
    link to the video's page here. No token or API access is needed; the owner connects the feed once in Pinterest."""
    from email.utils import format_datetime
    from datetime import timezone

    items = []
    for v in (videos(limit, 0) if on() else []):
        full = one(v["id"]) or v
        title = re.sub(r"\s*#\w+", "", v["title"]).strip() or v["title"]
        credit = _credit(full.get("desc", "")).replace("\n", " · ")
        desc = f"{title}. Indian street food Short — watch it on YouTube. {credit}".strip()[:480]
        pub = f"<pubDate>{format_datetime(v['published'].replace(tzinfo=timezone.utc))}</pubDate>" if v["published"] else ""
        img = f"https://i.ytimg.com/vi/{v['id']}/oar2.jpg"  # the Short's own 1080x1920 picture (tall, as Pinterest likes)
        items.append(f"<item><title>{_e(title[:100])}</title><link>{BASE_URL}/videos/{v['id']}</link>"
                     f'<guid isPermaLink="true">{BASE_URL}/videos/{v["id"]}</guid>{pub}'
                     f"<description>{_e(desc)}</description>"
                     f'<enclosure url="{img}" type="image/jpeg" length="0"/>'
                     f'<media:content url="{img}" medium="image" type="image/jpeg" width="1080" height="1920"/></item>')
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>'
            f"<title>Food Shorts — Raji Studio</title><link>{BASE_URL}/videos</link>"
            "<description>Indian street food and recipe Shorts, credited to their creators.</description><language>en</language>"
            + "".join(items) + "</channel></rss>\n")
