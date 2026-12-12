"""After the move to US times no day may be left with empty slots in the middle of the line."""
import os, sys, tempfile, collections
from datetime import timedelta
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, tuneups, quota, db  # noqa: E402,F401
from app.db import SessionLocal, Clip, Project, Destination, Channel, set_setting, utcnow  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)
IST = timedelta(hours=5, minutes=30)
US = "18:00, 22:30, 01:30, 05:30, 07:30"
now = utcnow().replace(second=0, microsecond=0)
with SessionLocal() as s:
    dest = Destination(name="T"); s.add(dest); s.flush()
    ch = Channel(kind="channel", query="q", mode="cc", destination_id=dest.id, auto=True, post_times=US, tz_offset=-330); s.add(ch); s.flush()
    p = Project(url="u", video_id="v1", title="t", channel="c", mode="cc", channel_ref=ch.id); s.add(p); s.flush()
    day0 = (now + IST).replace(hour=0, minute=0) - IST  # today 00:00 IST in UTC
    # videos already on YouTube at the OLD times (09-21 IST), a week ahead
    for i in range(1, 8):
        for hh in (9, 12, 15, 18, 21):
            if (i + hh) % 3 == 0:
                s.add(Clip(project_id=p.id, start=0, end=20, status="uploaded", destination_id=dest.id, youtube_id=f"y{i}{hh}", title="x",
                           publish_at=day0 + timedelta(days=i, hours=hh)))
    for i in range(60):
        s.add(Clip(project_id=p.id, start=0, end=20, status="queued", destination_id=dest.id, title=f"c{i}", publish_at=day0 + timedelta(days=30, hours=i)))
    s.commit(); did = dest.id
set_setting("posts_per_day", '{"n": 5, "times": "%s", "tz_offset": -330, "pull": true}' % US)
r = tuneups.respace_waiting(times=US, tz=-330, ahead=True)
with SessionLocal() as s:
    times = sorted(c.publish_at for c in s.query(Clip).filter(Clip.publish_at.isnot(None), Clip.publish_at > now))
days = collections.Counter(quota.pt_day_of(t) for t in times)
ks = sorted(days)
body = [days[k] for k in ks[2:-2]]  # skip the first days (lead time) and the last (partly filled)
print("per quota day:", [days[k] for k in ks])
ok(body and all(v == 5 for v in body), "every quota day in the middle of the line holds 5 videos")
