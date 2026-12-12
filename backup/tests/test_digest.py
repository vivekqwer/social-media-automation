"""The owner's morning report (app/digest.py): facts from the database, once a day, in the morning window."""
import os, sys, tempfile
from datetime import timedelta, datetime
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, digest, telegram, db  # noqa: E402,F401
from app.db import SessionLocal, Clip, Project, Destination, VideoStat, set_setting, get_setting  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

IST = timedelta(hours=5, minutes=30)
now = datetime(2026, 12, 10, 3, 0)  # 08:30 IST on 10 Dec
today0 = datetime(2026, 12, 9, 18, 30)  # IST midnight of 10 Dec as naive UTC
with SessionLocal() as s:
    dest = Destination(name="Foody"); s.add(dest); s.flush()
    p = Project(url="u", video_id="v1", title="t", channel="c", mode="cc"); s.add(p); s.flush()
    mk = lambda st, t, vid=None: Clip(project_id=p.id, start=0, end=20, status=st, destination_id=dest.id, youtube_id=vid, publish_at=t, title="T " + str(vid))
    s.add_all([mk("uploaded", today0 - timedelta(hours=10), "y1"), mk("uploaded", today0 - timedelta(hours=5), "y2"),
               mk("uploaded", now + timedelta(hours=6), "n1")] +
              [mk("queued", now + timedelta(days=2 + i // 5, hours=i % 5)) for i in range(12)] + [mk("failed", None)])
    s.add_all([VideoStat(video_id="y1", destination_id=dest.id, title="Idli Recipe", privacy="public", views=120),
               VideoStat(video_id="y2", destination_id=dest.id, title="Bhel", privacy="public", views=30)])
    s.commit()
out = digest.compose(now)
t = out["text"]
print(t)
ok("2 video(s) went live" in t and "150 views" in t, "yesterday's count and views")
ok("Idli Recipe (120 views)" in t, "the best video of yesterday")
ok("Next 24 h: 1" in t, "what is already scheduled for the next day")
ok("12 clip(s)" in t, "the waiting line")
ok(any("short" in x for x in out["problems"]) and any("failed" in x for x in out["problems"]), "short line and failed clip are named as problems")
sent = []
telegram.notify = lambda text, *a, **k: sent.append(text)
r = digest.digest_due(now=now)
ok(r.get("sent") is True and len(sent) == 1, "sent once in the morning window")
ok(digest.digest_due(now=now).get("skipped") == "not now" and len(sent) == 1, "not twice the same day")
set_setting("digest_day", "")
ok(digest.digest_due(now=datetime(2026, 12, 10, 12, 0)).get("skipped") == "not now", "not outside the morning window (17:30 IST)")
with SessionLocal() as s:
    s.query(Clip).update({"status": "draft"}); s.commit()
t2 = digest.compose(now)["text"]
ok("NO video went live" in t2, "a day with nothing live says so")
