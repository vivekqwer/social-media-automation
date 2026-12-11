"""Threads cross-poster (app/threads.py) with a fake httpx."""
import os, sys, tempfile
from datetime import timedelta
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, threads, meta, archive, telegram, db  # noqa: E402,F401
from app.db import SessionLocal, Clip, Project, utcnow, set_setting, get_setting  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

calls, answers = [], {}


class Resp:
    def __init__(self, j): self.j = j
    def json(self): return self.j


class FakeHttpx:
    def get(self, url, **kw):
        calls.append(("GET", url, kw)); return self._r(url)
    def post(self, url, **kw):
        calls.append(("POST", url, kw)); return self._r(url)
    def _r(self, url):
        a = answers.get(url.rsplit("/", 1)[-1] if url.rstrip("/").endswith(("threads", "threads_publish", "me")) else url.rsplit("/", 1)[-1])
        if isinstance(a, Exception): raise a
        return Resp(a if a is not None else {})


threads.httpx = FakeHttpx()
sent = []
telegram.notify = lambda text, *a, **k: sent.append(text)
threads._tell = lambda t: sent.append(t)
archive.on_server = lambda c: True

# not connected
ok(threads.start(1).get("skipped") == "not connected", "not connected -> skipped")
ok(threads.status()["connected"] is False, "status not connected")

# setup bad / good
answers["me"] = {"error": {"message": "Invalid OAuth access token"}}
try:
    threads.setup("bad"); ok(False, "bad token raises")
except ValueError as e:
    ok("did not accept" in str(e), "bad token -> friendly ValueError")
answers["me"] = {"id": "555", "username": "foody"}
st = threads.setup("good-token")
ok(st["connected"] and st["username"] == "foody" and st["on"], "setup ok")
ok(get_setting("threads_token") not in ("", "good-token"), "token stored encrypted")

now = utcnow()
with SessionLocal() as s:
    p = Project(url="u", video_id="v1", title="t", channel="c", mode="cc")
    pf = Project(url="u2", video_id="v2", title="t", channel="c", mode="film"); s.add_all([p, pf]); s.flush()
    mk = lambda pid=None, **kw: Clip(**{**dict(project_id=pid or p.id, start=0, end=20, status="uploaded", youtube_id="y",
                                               aspect="9:16", title="Best Biryani #shorts", attempted_at=now - timedelta(hours=5)), **kw})
    good = mk(meta_result={"instagram": "ig1", "ig_container": "c9"})
    notpub = mk(publish_at=now + timedelta(days=1))
    wide = mk(aspect="16:9")
    film = mk(pf.id)
    s.add_all([good, notpub, wide, film]); s.commit()
    gid, npid, wid, fid = good.id, notpub.id, wide.id, film.id

# caption
with SessionLocal() as s:
    cap = threads.caption(s.get(Clip, gid))
ok("#shorts" not in cap and "#biryani" in cap and len(cap) <= 500, "caption cleaned, one topic tag: " + repr(cap))
long = Clip(title="x " * 400)
ok(len(threads.caption(long)) <= 500, "long caption <= 500")

# ineligible
ok("skipped" in threads.start(npid), "not public skipped")
ok("skipped" in threads.start(wid), "not 9:16 skipped")
ok("skipped" in threads.start(fid), "mode not in CROSSPOST_MODES skipped")

# eligible
answers["threads"] = {"id": "cont1"}
r = threads.start(gid)
with SessionLocal() as s:
    mr = s.get(Clip, gid).meta_result; mdone = s.get(Clip, gid).meta_done
ok(r.get("container") == "cont1" and mr.get("threads_container") == "cont1" and mr.get("threads_at"), "container created and stored")
ok(mr.get("instagram") == "ig1" and mr.get("ig_container") == "c9", "existing meta_result keys kept")
ok(not mdone, "meta_done untouched")
post = [c for c in calls if c[0] == "POST"][-1]
ok(post[2]["data"]["media_type"] == "VIDEO" and "/media/" in post[2]["data"]["video_url"] and post[1].endswith("/555/threads"), "container call params")
ok(threads.status()["pending"] == 1, "pending counted")
ok("skipped" in threads.start(gid), "not started twice")

# finish: in progress then finished
answers["cont1"] = {"status": "IN_PROGRESS"}
ok(threads.finish_due()["published"] == 0, "in progress waits")
answers["cont1"] = {"status": "FINISHED"}
answers["threads_publish"] = {"id": "post1"}
r = threads.finish_due()
with SessionLocal() as s:
    mr = s.get(Clip, gid).meta_result
ok(r["published"] == 1 and mr.get("threads") == "post1" and mr.get("instagram") == "ig1", "finish publishes, keys kept")
ok(any("Also posted to Threads" in t for t in sent), "owner told once")
n = len(sent); threads.finish_due()
ok(len(sent) == n and threads.status()["pending"] == 0, "no second notification")

# error stored
with SessionLocal() as s:
    e = mk(meta_result={"threads_container": "cont2", "threads_at": now.isoformat() + "Z"}); s.add(e); s.commit(); eid = e.id
answers["cont2"] = {"status": "ERROR", "error_message": "bad video"}
threads.finish_due()
with SessionLocal() as s:
    ok("ERROR" in (s.get(Clip, eid).meta_result.get("threads_error") or ""), "ERROR stored as threads_error")

# old container (2 h)
with SessionLocal() as s:
    o = mk(meta_result={"threads_container": "cont3", "threads_at": (now - timedelta(hours=3)).isoformat() + "Z"}); s.add(o); s.commit(); oid = o.id
answers["cont3"] = {"status": "IN_PROGRESS"}
threads.finish_due()
with SessionLocal() as s:
    ok("2 hours" in (s.get(Clip, oid).meta_result.get("threads_error") or ""), "older than 2 h -> error")

# expired token notified once
with SessionLocal() as s:
    t = mk(meta_result={"threads_container": "cont4", "threads_at": now.isoformat() + "Z"}); s.add(t); s.commit()
answers["cont4"] = {"error": {"message": "Error validating access token: Session has expired"}}
sent.clear(); threads.finish_due(); threads.finish_due()
ok("refused the login" in get_setting("threads_error") and sum("Threads" in x for x in sent) == 1, "expired token -> error + one notice")
set_setting("threads_error", "")

# post_due: PER_RUN and daily cap
with SessionLocal() as s:
    s.query(Clip).delete()
    ids = []
    for i in range(5):
        c = mk(attempted_at=now - timedelta(hours=5 + i)); s.add(c)
    s.commit()
answers["threads"] = {"id": "contN"}
r = threads.post_due()
ok(r["started"] == 2, "PER_RUN = 2 started")
with SessionLocal() as s:
    s.query(Clip).delete()
    for i in range(7):
        s.add(mk(meta_result={"threads": "p%d" % i, "threads_container": "x", "threads_at": (now - timedelta(hours=1)).isoformat() + "Z"}))
    for i in range(3):
        s.add(mk(attempted_at=now - timedelta(hours=5 + i)))
    s.commit()
r = threads.post_due()
ok(r["started"] == 1, "daily cap 8: 7 used, only 1 more started")
r = threads.post_due()
ok(r["started"] == 0, "cap reached")

# never raises
answers["threads"] = RuntimeError("network down")
with SessionLocal() as s:
    s.query(Clip).delete(); s.add(mk()); s.commit()
threads.httpx = type("B", (), {"get": lambda *a, **k: (_ for _ in ()).throw(OSError("down")),
                              "post": lambda *a, **k: (_ for _ in ()).throw(OSError("down"))})()
try:
    r = threads.post_due(); ok(isinstance(r, dict), "post_due survives network error")
except Exception as ex:
    ok(False, "post_due raised " + repr(ex))
with SessionLocal() as s:
    s.add(mk(meta_result={"threads_container": "z", "threads_at": now.isoformat() + "Z"})); s.commit()
try:
    threads.finish_due(); ok(True, "finish_due survives network error")
except Exception as ex:
    ok(False, "finish_due raised " + repr(ex))

# the archive keeps the server copy while Threads still has to post it (the PC may be off by then)
threads.httpx = FakeHttpx()
set_setting("threads_error", "")
with SessionLocal() as s:
    s.query(Clip).delete()
    ig_done = mk(meta_result={"instagram": "ig1", "facebook": "fb1", "ig_container": "c1"}, meta_done=True)
    th_done = mk(meta_result={"instagram": "ig2", "threads": "t2"}, meta_done=True)
    old = mk(attempted_at=now - timedelta(days=5), meta_result={"instagram": "ig3"}, meta_done=True)
    soon = mk(publish_at=now + timedelta(days=2))
    filmc = mk(pf.id)
    s.add_all([ig_done, th_done, old, soon, filmc]); s.commit()
    pp, ppf = s.get(Project, p.id), s.get(Project, pf.id)
    ok(archive.crosspost_pending(ig_done, pp, True, now), "IG/FB done, Threads not yet -> copy kept")
    ok(not archive.crosspost_pending(th_done, pp, True, now), "Threads done too -> copy may go")
    ok(not archive.crosspost_pending(old, pp, True, now), "public for days (backfill only) -> not kept for Threads")
    ok(archive.crosspost_pending(soon, pp, True, now), "scheduled Short kept until it goes public")
    ok(not threads.wants_file(filmc, ppf, now), "film source not kept for Threads")
    set_setting("threads_on", "0")
    ok(not archive.crosspost_pending(ig_done, pp, True, now), "Threads switched off -> copy may go")
    set_setting("threads_on", "1"); set_setting("threads_error", "Threads refused the login")
    ok(not archive.crosspost_pending(ig_done, pp, True, now), "Threads login broken -> copy may go")
    set_setting("threads_error", "")
