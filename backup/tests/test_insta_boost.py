"""Instagram boost (2026-12-11): Reel caption with hashtags, older YouTube Shorts posted a few a day (most watched
first), Threads keys in meta_result never block or get lost by the Instagram / Facebook post."""
import os, sys, tempfile
from datetime import timedelta
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "boost-test-pass-81"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from fastapi.testclient import TestClient  # noqa: E402
from app import main, meta, archive  # noqa: E402
from app.db import SessionLocal, Destination, Project, Clip, VideoStat, set_setting, utcnow  # noqa: E402
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)
calls = []


class R:
    def __init__(self, d): self.d = d
    def json(self): return self.d


def fake_get(url, params=None, **k):
    if url.endswith("/me/accounts"):
        return R({"data": [{"id": "PAGE1", "name": "Foody Page", "access_token": "PAGETOKEN123",
                            "instagram_business_account": {"id": "IG1", "username": "foodfallen"}}]})
    return R({"status_code": "IN_PROGRESS"})


n = [0]


REEL = [False]


def fake_post(url, data=None, **k):
    calls.append((url, dict(data or {})))
    if url.endswith("/video_reels"):
        if not REEL[0]:
            return R({"error": {"message": "no reels"}})
        return R({"video_id": "RV1", "upload_url": "https://rupload.example/RV1"} if data.get("upload_phase") == "start" else {"success": True})
    if "rupload" in url:
        return R({"success": True})
    if url.endswith("/IG1/media"):
        n[0] += 1
        return R({"id": f"CONT{n[0]}"})
    if url.endswith("/videos"):
        return R({"id": "FBVID"})
    return R({})


meta.httpx.get, meta.httpx.post = fake_get, fake_post
now = utcnow()
with TestClient(main.app) as tc:
    tc.post("/api/login", json={"username": "admin", "password": "boost-test-pass-81"})
    r = tc.post("/api/meta/setup", json={"token": "USERTOKEN-abcdefghijklmnop"}).json()
    ok(r["connected"] and r["instagram"] == "foodfallen", "connected")
    ok(r.get("backfill") is True, "older Shorts are posted by default")
    out = os.path.join(d, "o.mp4"); open(out, "wb").write(b"video-bytes")
    with SessionLocal() as s:
        s.add(Destination(channel_id="UC1", name="Foody", token="x")); s.commit()
        p = Project(url="u", video_id="abcdefghijk", title="Pindi Chole Bhature at Rajan Ji, Delhi", channel="Cook", mode="cc", duration=60)
        s.add(p); s.commit()
        mk = lambda vid, age, **kw: Clip(project_id=p.id, start=0, end=30, aspect="9:16", status="uploaded", youtube_id=vid,
                                         title=f"Chole Bhature for ₹60 😱 #shorts #cholebhature {vid}", description="Credit: Cook",
                                         output_path=out, attempted_at=now - age, created_at=now - age, tags=["chole bhature"], **kw)
        s.add_all([mk("FRESH", timedelta(hours=1)),
                   mk("OLD1", timedelta(days=6)), mk("OLD2", timedelta(days=7)), mk("OLD3", timedelta(days=8)),
                   mk("THR", timedelta(hours=2), meta_result={"threads": "T1", "threads_at": now.isoformat() + "Z"})])
        s.add_all([VideoStat(video_id="OLD1", views=10), VideoStat(video_id="OLD2", views=900), VideoStat(video_id="OLD3", views=50)])
        s.commit()
        ids = {c.youtube_id: c.id for c in s.query(Clip)}

    res = meta.crosspost(ids["FRESH"])
    cap = [c[1] for c in calls if c[0].endswith("/IG1/media")][0]["caption"]
    tags = [w for w in cap.split() if w.startswith("#")]
    ok("#shorts" not in cap.lower() and 5 <= len(tags) <= 12, f"Reel caption: hashtags, never #shorts ({len(tags)})")
    ok("Credit: Cook" in cap and "#cholebhature" in cap, "credit kept, dish hashtag added")
    fbcap = [c[1] for c in calls if c[0].endswith("/videos")][0]["description"]
    ok("#shorts" not in fbcap and 1 <= len([w for w in fbcap.split() if w.startswith("#")]) <= 5 and "Credit: Cook" in fbcap,
       "Facebook: same hook + credit, the 5 strongest hashtags (Reel refused here: posted as a Page video)")
    REEL[0] = True
    with SessionLocal() as s:
        c = s.get(Clip, ids["OLD3"]); fid = c.id
    calls.clear()
    res = meta.crosspost(fid)
    ok(res.get("facebook") == "RV1" and res.get("facebook_reel") and not [c for c in calls if c[0].endswith("/videos")],
       f"Facebook Reel when the Page allows it {res}")
    REEL[0] = False
    with SessionLocal() as s:
        c = s.get(Clip, fid); c.meta_result = None; c.meta_done = False; s.commit()

    res = meta.crosspost(ids["THR"])
    with SessionLocal() as s:
        mr = s.get(Clip, ids["THR"]).meta_result
    ok(res.get("ig_container") and mr.get("threads") == "T1" and mr.get("ig_container"), "a Threads post does not block Instagram, its keys stay")
    with SessionLocal() as s:
        c = s.get(Clip, ids["OLD1"]); c.meta_result = {"threads": "T9"}; s.commit()
        c = s.get(Clip, ids["OLD1"])
        ok(archive.crosspost_pending(c, s.get(Project, c.project_id), True, now) is False, "old clip with only Threads keys: server copy not held for Instagram")
        c.meta_result = None; s.commit()

    calls.clear()
    r1 = meta.post_due()
    started = [c[1]["caption"] for c in calls if c[0].endswith("/IG1/media")]
    ok(r1.get("backfilled") == 1 and len(started) == 1 and "OLD2" in started[0], f"one older Short per run, the most watched first {r1}")
    for _ in range(6):
        meta.post_due()
    with SessionLocal() as s:
        bf = [c.youtube_id for c in s.query(Clip) if (c.meta_result or {}).get("backfill")]
    ok(len(bf) == 3, f"all three older Shorts done over the runs {bf}")
    with SessionLocal() as s:
        p2 = s.query(Project).first()
        for i in range(4):
            s.add(Clip(project_id=p2.id, start=0, end=30, aspect="9:16", status="uploaded", youtube_id=f"X{i}", title="Samosa",
                       description="d", output_path=out, attempted_at=now - timedelta(days=9), created_at=now - timedelta(days=9)))
        s.commit()
    for _ in range(5):
        meta.post_due()
    with SessionLocal() as s:
        bf = [c.youtube_id for c in s.query(Clip) if (c.meta_result or {}).get("backfill")]
    ok(len(bf) == meta.BACKFILL_PER_DAY, f"never more than {meta.BACKFILL_PER_DAY} older Shorts in 24 hours ({len(bf)})")

    r = tc.post("/api/meta/backfill", json={"on": False}).json()
    ok(r["backfill"] is False, "switch off from the dashboard")
    with SessionLocal() as s:
        s.query(Clip).filter(Clip.youtube_id.like("X%")).update({"meta_result": None}, synchronize_session=False)
        for c in s.query(Clip):
            if (c.meta_result or {}).get("backfill"):
                c.meta_result = {**c.meta_result, "backfill_at": (now - timedelta(days=2)).isoformat() + "Z"}
        s.commit()
    calls.clear()
    meta.post_due()
    ok(not [c for c in calls if c[0].endswith("/IG1/media")], "switched off: no older Short is posted")
    html = open(os.path.join(os.environ.get("RS_CODE", r"D:\fix-safe"), "static", "index.html"), encoding="utf-8").read()
    ok("mt-bf" in html and "/api/meta/backfill" in html, "dashboard has the switch")
