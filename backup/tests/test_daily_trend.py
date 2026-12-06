"""Daily USA-first food keywords: old tags always kept, each video gets its publishing day's words once, waiting clips in
the database, scheduled videos by videos.update (capped), films skipped, owner only."""
import json, os, sys, tempfile
from datetime import timedelta
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, daily_trend as dt, youtube, quota, comments, tenant  # noqa: E402,F401
from app import db  # noqa: E402
from app.db import SessionLocal, Clip, Project, Destination, get_setting, utcnow  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

SUG = {"street food": ["street food in usa", "street food near me", "street food recipes at home"],
       "indian food in usa": ["indian food in usa restaurants", "indian food in usa"], }
dt._get = lambda q, hl="en", gl="US": SUG.get(q, [q + " trending now"])
w = dt.research()
ok(w["us"] and "street food near me" not in w["us"] and "street food in usa" in w["us"], "USA phrases, junk like 'near me' dropped")
ok("indian food in usa restaurants" in w["people"], "a second list for Indians in the USA")
ok(all(2 <= len(p.split()) <= 5 for p in w["us"] + w["people"]), "2-5 word phrases only")

old = ["street food", "mumbai chaat", "shorts"]
m = dt.merge_tags(old, ["street food", "crispy chaat bites", "easy indian recipe"])
ok(m[:3] == old and "crispy chaat bites" in m and m.count("street food") == 1, "old tags first and kept, no duplicates")
big = dt.merge_tags(["x" * 29] * 14, ["new phrase here"])
ok(sum(len(t) + 1 for t in big) <= dt.TAG_BUDGET + 30, "tag budget respected")
ok(len(dt.pick({"us": [str(i) + " aa" for i in range(30)], "people": ["p a", "p b", "p c", "p d", "p e"]}, 7)) == dt.MAX_WORDS, "12 phrases per video")

day = dt.day_key()
words = dt.today_words()
ok(words and json.loads(get_setting("daily_kw:" + day))["us"], "today's words saved once")
calls = []
dt._get = lambda *a, **k: calls.append(a) or []
dt.today_words()
ok(not calls, "second call the same day asks nothing")

now = utcnow()
with SessionLocal() as s:
    dest = Destination(name="F"); s.add(dest); s.flush()
    p = Project(url="u", video_id="v", title="t", channel="c", mode="cc"); s.add(p); s.flush()
    mk = lambda **k: s.add(Clip(project_id=p.id, destination_id=dest.id, **k))
    mk(status="queued", publish_at=now + timedelta(hours=10), tags=["old a", "old b"], kw={})
    mk(status="queued", publish_at=now + timedelta(days=5), tags=["far"], kw={})
    mk(status="queued", publish_at=now + timedelta(hours=10), tags=["film"], kw={"film": {"state": "made"}})
    for i in range(8):
        mk(status="uploaded", youtube_id="yt%d" % i, publish_at=now + timedelta(hours=5 + i), tags=["u%d" % i], kw={})
    mk(status="uploaded", youtube_id="ytfar", publish_at=now + timedelta(days=4), tags=["x"], kw={})
    s.commit()
sent = []
youtube.set_tags = lambda did, vid, tags, edit_title=True: sent.append((vid, tags))
quota.can_update = lambda n=0: True
comments.uploads_waiting = lambda: 0
r = dt.daily_due()
with SessionLocal() as s:
    rows = {c.id: c for c in s.query(Clip).all()}
q = [c for c in rows.values() if c.status == "queued"]
ok(r["db"] == 1 and any(c.tags[:2] == ["old a", "old b"] and len(c.tags) > 2 for c in q), "waiting clip due soon: old tags kept + words added")
ok(all(c.tags == ["far"] for c in q if c.tags and c.tags[0] == "far"), "a clip 5 days away is left alone")
ok(any(c.tags == ["film"] for c in q), "films are left alone")
ok(r["youtube"] == dt.DAILY_UPDATES and len(sent) == dt.DAILY_UPDATES, "videos.update capped at %d a day" % dt.DAILY_UPDATES)
ok(all(t[1][0].startswith("u") for t in sent) and all(len(t[1]) > 1 for t in sent), "YouTube tags = old first + words")
sent.clear(); r2 = dt.daily_due()
ok(r2["youtube"] == 2 and len(sent) == 2 and all(v not in ("ytfar",) for v, _ in sent), "next run does the rest (2 left), never the far one")
sent.clear(); r3 = dt.daily_due()
ok(not sent and r3["db"] == 0, "everything done today is not done twice")
with tenant.use(5):
    ok(dt.daily_due().get("skipped") == "owner only", "a customer copy does nothing")
