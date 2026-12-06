"""The waiting line follows what works (perf_order) and moves to US-friendly times (tuneups.migrate_us_times)."""
import os, sys, tempfile, json
from datetime import timedelta
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, perf_order, tuneups, learn, db  # noqa: E402,F401
from app.db import SessionLocal, Clip, Project, Destination, Channel, set_setting, get_setting, utcnow  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

# ---- pure parts
ok(perf_order.clip_score({"idli"}, 1, {"idli": 3.0}, {1: 1.0}) == 2.0, "score = average of best word and source")
ok(perf_order.clip_score({"x"}, 9, {}, {}) == 1.0, "nothing known = usual")
ok(perf_order.order_by_score([(1, 1.0), (2, 3.0), (3, 1.0), (4, 3.0)]) == [2, 4, 1, 3], "best first, ties keep their order")

# ---- the line is handed out again by score; the set of times does not change
with SessionLocal() as s:
    dest = Destination(name="T"); s.add(dest); s.flush()
    ch = Channel(kind="channel", query="q", mode="cc", destination_id=dest.id, auto=True, post_times="09:00, 12:00", tz_offset=-330)
    s.add(ch); s.flush()
    p = Project(url="u", video_id="v1", title="t", channel="c", mode="cc", channel_ref=ch.id); s.add(p); s.flush()
    base = utcnow() + timedelta(days=5)
    titles = ["Dull clip one", "Idli recipe soft", "Dull clip two", "Idli special making"]
    rows = []
    for i, t in enumerate(titles):
        rows.append(Clip(project_id=p.id, start=0, end=20, status="queued", destination_id=dest.id, title=t, tags=[],
                         publish_at=base + timedelta(hours=3 * i)))
    s.add_all(rows); s.commit()
    ids = [r.id for r in rows]; times = [r.publish_at for r in rows]
learn.enabled = lambda: True
learn.current = lambda: {"enough": True, "words": [{"key": w, "ratio": 3.0} for w in learn.words_of("Idli recipe", [])], "sources": []}
r = perf_order.reorder_due(force=True)
with SessionLocal() as s:
    got = {c.id: c.publish_at for c in s.query(Clip).all()}
ok(sorted(got.values()) == sorted(times), "the same times are used: " + str(r))
ok(got[ids[1]] < got[ids[0]] and got[ids[3]] < got[ids[0]] and got[ids[1]] < got[ids[2]], "idli clips go before the dull ones")
before = dict(got)
perf_order.reorder_due(force=True)
with SessionLocal() as s:
    ok({c.id: c.publish_at for c in s.query(Clip).all()} == before, "a second run changes nothing")
ok(perf_order.reorder_due() == {"skipped": "done today"}, "works once a day")

# ---- US times: waiting clips (not on YouTube) move; one on YouTube keeps its time
with SessionLocal() as s:
    dest = s.query(Destination).first()
    p = s.query(Project).first()
    on_yt = Clip(project_id=p.id, start=0, end=20, status="uploaded", destination_id=dest.id, youtube_id="yt1", title="x",
                 publish_at=utcnow() + timedelta(hours=30)); s.add(on_yt); s.commit(); yt_t = on_yt.publish_at; yt_id = on_yt.id
set_setting(tuneups.MIG_FIVE, "1")
res = tuneups.migrate_us_times()
ok(res.get("done") is True, "US times set: " + str({k: v for k, v in res.items() if k != "respaced"}))
IST = timedelta(hours=5, minutes=30)
with SessionLocal() as s:
    q = [c.publish_at for c in s.query(Clip).filter(Clip.status == "queued").all()]
    good = {"18:00", "22:30", "01:30", "05:30", "07:30"}
    ok(all((t + IST).strftime("%H:%M") in good for t in q), "queued clips sit on US-friendly IST times: " + str(sorted({(t + IST).strftime("%H:%M") for t in q})))
    ok(s.get(Clip, yt_id).publish_at == yt_t, "a video already on YouTube keeps its time")
ok(tuneups.migrate_us_times().get("done") is False, "done once")
