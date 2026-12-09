"""Safe fixes (2026-12-05): (1) a clip whose helper-PC download was bot-checked is retried by the watchdog, (2) a moment
already clipped for a channel is not made again, (3) one Creative Commons creator may not fill the queue."""
import os, sys, tempfile
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, autopilot, quality, watchdog  # noqa: E402,F401
from app import db  # noqa: E402
from app.db import SessionLocal, Clip, Project, Destination, Channel, set_setting  # noqa: E402
db.Base.metadata.create_all(db.engine)

ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

# ---- 1. watchdog classification
BOT = ("The helper PC could not get this video (3 tries): YouTube blocked this server (bot check). Start the Helper PC "
       "(My channels → Helper PC) and press Re-render — your PC fetches the video. — press Re-download video to try again.")
ok(watchdog.classify(BOT) == "helper", "bot-checked helper download is retried once a helper is online")
ok(watchdog.classify("The helper PC could not get this video (3 tries): Video unavailable — press Re-download") is None,
   "an unavailable video stays failed")
ok(watchdog.classify("The helper PC could not get this video (3 tries): This video was removed by the uploader") is None,
   "a removed video stays failed")
ok(watchdog.classify("Blocked in your country") is None, "another 'blocked' reason stays failed")
ok(watchdog.classify("HttpError 403 copyright claim blocked") is None, "copyright stays failed")

# ---- 2 + 3. moment_taken and the creator share
with SessionLocal() as s:
    dest = Destination(name="T"); s.add(dest); s.flush()
    p = Project(url="u", video_id="vid1", title="t", channel="Creator A", mode="cc"); s.add(p); s.flush()
    s.add(Clip(project_id=p.id, start=100, end=120, status="queued", destination_id=dest.id)); s.commit()
    did, pid = dest.id, p.id
    ok(quality.moment_taken(s, pid, did, 100, 120), "the same moment is taken")
    ok(quality.moment_taken(s, pid, did, 105, 125), "75% overlap is taken")
    ok(not quality.moment_taken(s, pid, did, 119, 139), "touching edges are not taken")
    ok(not quality.moment_taken(s, pid, did, 300, 320), "another part of the video is free")
    ok(not quality.moment_taken(s, pid, did + 1, 100, 120), "another channel may use the same moment")
    s.query(Clip).update({"status": "draft"}); s.commit()
    ok(not quality.moment_taken(s, pid, did, 100, 120), "a rejected / draft clip does not block the moment")

    # share cap: Creator A already has the cap waiting -> _make_clips skips; Creator B is made
    set_setting("queue_cap", "40")  # cap = max(8, 40 // 4) = 10
    ok(autopilot.creator_share_cap() == 10, "share cap is a quarter of the queue (10 for 40)")
    for i in range(10):
        s.add(Clip(project_id=pid, start=1000 + i * 30, end=1020 + i * 30, status="queued", destination_id=did))
    s.commit()
    ch = Channel(kind="channel", query="q", mode="cc", destination_id=did, clips_per_video=1, clip_len=20, aspect="9:16",
                 captions=False); s.add(ch); s.commit()
    from app import niche_guard
    niche_guard.off_topic_video = lambda *a, **k: False
    autopilot.is_cc = lambda lic: True
    info = lambda ch_name, vid: {"video_id": vid, "title": "t", "channel": ch_name, "channel_url": "https://x/" + ch_name,
                                 "license": "cc", "duration": 100, "description": "", "tags": []}
    autopilot.fetch_info = lambda url: info("Creator A", url[-5:])
    log = []
    r = autopilot._process_video(s, ch, "vidXX", log)
    ok(r is False and "the most one creator may have" in log[-1], "a creator at the cap is skipped (" + log[-1][:70] + ")")
    ok(s.query(Project).filter(Project.video_id == "vidXX").count() == 0, "no empty Project is left behind")
    with SessionLocal() as s2:
        pass

# ---- plain look for new clips (owner's copy)
from app import tenant
ok(autopilot.plain_look() is True, "plain look is on by default in the owner's copy")
set_setting("plain_look", "0")
ok(autopilot.plain_look() is False, "plain_look = 0 brings the old look back")

# ---- old e-mail-less creators in the inbox are skipped once
from app import permissions as perm
perm._save({"a": {"channel_id": "a", "name": "A", "status": "new", "email_checked": True},
            "b": {"channel_id": "b", "name": "B", "status": "new", "email": "b@x.com", "email_checked": True},
            "c": {"channel_id": "c", "name": "C", "status": "new"}})
r = perm.skip_no_email_once()
d2 = perm._load()
ok(r == {"done": True, "skipped": 1} and d2["a"]["status"] == "skipped" and d2["b"]["status"] == "new" and d2["c"]["status"] == "new",
   "only a checked creator without an e-mail is skipped: " + str(r))
ok(perm.skip_no_email_once() == {"done": False}, "done once")
