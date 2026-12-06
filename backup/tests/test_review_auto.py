"""Review clips nobody answers in 2 hours go up by themselves (app/review_auto.py)."""
import os, sys, tempfile
from datetime import timedelta
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, review_auto, db  # noqa: E402,F401
from app.db import SessionLocal, Clip, Project, Destination, set_setting, utcnow  # noqa: E402
from fastapi import HTTPException  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

ok(review_auto.hours() == 2.0, "default is 2 hours")
with SessionLocal() as s:
    dest = Destination(name="T"); s.add(dest); s.flush()
    p = Project(url="u", video_id="v1", title="t", channel="c", mode="cc"); s.add(p); s.flush()
    mk = lambda age, st="rendered": Clip(project_id=p.id, start=0, end=20, status=st, destination_id=dest.id, created_at=utcnow() - timedelta(hours=age))
    rows = [mk(3), mk(1), mk(5, "queued"), mk(4)]
    s.add_all(rows); s.commit()
    old1, young, queued, old2 = [r.id for r in rows]
called = []
def fake(cid, body):
    called.append(cid)
    if cid == old2:
        raise HTTPException(400, "no real content")
main.approve_clip = fake
r = review_auto.review_auto_due()
ok(sorted(called) == sorted([old1, old2]), "only rendered clips older than 2 h are approved: " + str(called))
ok(r == {"approved": 1, "stayed": 1}, "a refused clip stays in review: " + str(r))
set_setting("review_auto_hours", "0"); called.clear()
ok(review_auto.review_auto_due() == {"skipped": "off"} and not called, "0 hours = never by itself")
set_setting("review_auto_hours", "6"); called.clear()
ok(review_auto.review_auto_due() == {"approved": 0} and not called, "6 hours: a 3-5 h old clip still waits")
ok(review_auto.set_hours(500) == 168.0, "set_hours is capped at one week")
from app import acl
set_setting("review_auto_hours", "1"); called.clear()
acl.auto_upload = lambda: False
ok(review_auto.review_auto_due().get("skipped") and not called, "administrator-required approval is never bypassed")
