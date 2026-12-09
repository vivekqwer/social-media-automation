"""Review clips nobody answers in 2 hours go up by themselves (app/review_auto.py)."""
import os, sys, tempfile, time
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
n = [0]
def mk(p, dest, age, st="rendered", film=False, rendered_ago=None):
    n[0] += 1
    f = os.path.join(d, f"o{n[0]}.mp4"); open(f, "wb").write(b"x")
    t = time.time() - 3600 * (rendered_ago if rendered_ago is not None else age); os.utime(f, (t, t))
    return Clip(project_id=p.id, start=0, end=20, status=st, destination_id=dest.id, output_path=f,
                kw={"film": {"state": "approve"}} if film else None, created_at=utcnow() - timedelta(hours=age))
with SessionLocal() as s:
    dest = Destination(name="T"); s.add(dest); s.flush()
    p = Project(url="u", video_id="v1", title="t", channel="c", mode="cc"); s.add(p); s.flush()
    rows = [mk(p, dest, 3), mk(p, dest, 1), mk(p, dest, 5, "queued"), mk(p, dest, 4), mk(p, dest, 6, film=True),
            mk(p, dest, 6, rendered_ago=0.5)]
    s.add_all(rows); s.commit()
    old1, young, queued, old2, film, rerendered = [r.id for r in rows]
called = []
def fake(cid, body):
    called.append(cid)
    if cid == old2:
        raise HTTPException(400, "no real content")
main.approve_clip = fake
r = review_auto.review_auto_due()
ok(sorted(called) == sorted([old1, old2]), "only old rendered clips: no young one, no film, no freshly re-rendered one: " + str(called))
ok(r == {"approved": 1, "stayed": 1}, "a refused clip stays in review: " + str(r))
for _ in range(3):
    called.clear(); review_auto.review_auto_due()
called.clear(); review_auto.review_auto_due()
ok(old2 not in called, "a clip refused 3 times is left for the owner (it never blocks the others)")
set_setting("review_auto_hours", "0"); called.clear()
ok(review_auto.review_auto_due() == {"skipped": "off"} and not called, "0 hours = never by itself")
set_setting("review_auto_hours", "6"); called.clear()
ok(review_auto.review_auto_due() == {"approved": 0} and not called, "6 hours: a 3-5 h old clip still waits")
ok(review_auto.set_hours(500) == 168.0, "set_hours is capped at one week")
from app import acl, tenant
set_setting("review_auto_hours", "1"); called.clear()
tenant.current = lambda: "someone-else"
ok(review_auto.review_auto_due().get("skipped") == "owner only" and not called, "customers' copies are never touched")
tenant.current = lambda: tenant.OWNER
acl.auto_upload = lambda: False
ok(review_auto.review_auto_due().get("skipped") and not called, "administrator-required approval is never bypassed")
