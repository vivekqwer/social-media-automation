import os, sys, tempfile, time
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"; os.environ["APP_PASSWORD"] = "meta-test-pass-81"
sys.path.insert(0, r"D:\integ-final")
from fastapi.testclient import TestClient
from app import main, meta
from app.db import SessionLocal, Destination, Project, Clip, get_setting
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)
calls = []


class R:
    def __init__(self, d): self.d = d
    def json(self): return self.d


def fake_get(url, params=None, **k):
    calls.append(("GET", url))
    if url.endswith("/me/accounts"):
        return R({"data": [{"id": "PAGE1", "name": "Foody Page", "access_token": "PAGETOKEN123", "instagram_business_account": {"id": "IG1", "username": "foody.fan"}}]})
    return R({"status_code": "FINISHED"})


def fake_post(url, data=None, **k):
    calls.append(("POST", url, dict(data or {})))
    if url.endswith("/IG1/media"):
        return R({"id": "CONT1"})
    if url.endswith("/media_publish"):
        return R({"id": "IGPOST1"})
    if url.endswith("/videos"):
        return R({"id": "FBVID1"})
    return R({})


meta.httpx.get, meta.httpx.post = fake_get, fake_post
meta.time.sleep = lambda s: None
with TestClient(main.app) as tc:
    tc.post("/api/login", json={"username": "admin", "password": "meta-test-pass-81"})
    r = tc.post("/api/meta/setup", json={"token": "USERTOKEN-abcdefghijklmnop"}).json()
    ok(r["connected"] and r["page"] == "Foody Page" and r["instagram"] == "foody.fan", "Page + Instagram found from the token")
    ok("PAGETOKEN123" not in (get_setting("meta_token") or ""), "Page token stored encrypted")
    with SessionLocal() as s:
        s.add(Destination(channel_id="UC1", name="Foody", token="x")); s.commit()
        out = os.path.join(d, "o.mp4"); open(out, "wb").write(b"video-bytes")
        p_cc = Project(url="u", video_id="abcdefghijk", title="T", channel="Cook", mode="cc", duration=60); s.add(p_cc)
        p_perm = Project(url="u", video_id="bbbbbbbbbbb", title="T", channel="Cook", mode="permission", duration=60); s.add(p_perm); s.commit()
        s.add_all([Clip(project_id=p_cc.id, start=0, end=30, aspect="9:16", status="uploaded", youtube_id="Y1", title="Samosa", description="#shorts\n\nCredit: Cook\n--- Original description ---\nxyz", output_path=out),
                   Clip(project_id=p_perm.id, start=0, end=30, aspect="9:16", status="uploaded", youtube_id="Y2", title="Perm", description="d", output_path=out)])
        s.commit()
    res = meta.crosspost(1)
    ok(res.get("instagram") == "IGPOST1" and res.get("facebook") == "FBVID1", f"posted to Instagram + Facebook {res}")
    cap = [c[2] for c in calls if c[0] == "POST" and c[1].endswith("/IG1/media")][0]["caption"]
    ok("Samosa" in cap and "Credit: Cook" in cap and "Original description" not in cap, "caption keeps title + credit")
    ok(meta.crosspost(1).get("skipped"), "never posted twice")
    ok(meta.crosspost(2).get("skipped"), "permission-mode clips are not cross-posted")
    url = [c[2] for c in calls if c[0] == "POST" and c[1].endswith("/IG1/media")][0]["video_url"]
    path = url.split("://", 1)[1].split("/", 1)[1]
    ok(tc.get("/" + path).content == b"video-bytes", "signed link serves the video without login")
    bad = "/" + path.rsplit("/", 1)[0] + "/" + "0" * 32 + ".mp4"
    ok(tc.get(bad).status_code == 404, "wrong signature refused")
    exp_old = f"/media/1/{int(time.time()) - 10}/{meta._sig(1, int(time.time()) - 10)}.mp4"
    ok(tc.get(exp_old).status_code == 404, "expired link refused")

# ---------------------------------------------------------------- the Page permission is lost (16 Dec 2026)
from datetime import timedelta  # noqa: E402
from app.db import set_setting, utcnow  # noqa: E402
LOST = ("Any of the pages_read_engagement, pages_manage_metadata,\n        pages_read_user_content, pages_manage_ads, pages_show_list or "
        "pages_messaging permission(s) must be granted before impersonating a user's page.")
told, posts = [], []
meta._tell = lambda t: told.append(t)
good = {"v": False}


def g2(url, params=None, **k):
    if url.endswith("/me/accounts"):
        return fake_get(url, params)
    return R({"status_code": "FINISHED", "data": []} if good["v"] else {"error": {"message": LOST}})


def p2(url, data=None, **k):
    posts.append(url)
    return fake_post(url, data) if good["v"] else R({"error": {"message": LOST}})


meta.httpx.get, meta.httpx.post = g2, p2
with SessionLocal() as s:
    old = Clip(project_id=1, start=0, end=30, aspect="9:16", status="uploaded", youtube_id="Y8", title="Old", output_path=out,
               meta_result={"instagram_error": LOST, "facebook_error": LOST, "tried_at": "x", "threads": "T1"})
    half = Clip(project_id=1, start=0, end=30, aspect="9:16", status="uploaded", youtube_id="Y7", title="Half", output_path=out,
                meta_result={"instagram_error": LOST, "facebook": "FB9"})
    n1, n2 = (Clip(project_id=1, start=0, end=30, aspect="9:16", status="uploaded", youtube_id=f"Z{i}", title=f"N{i}", output_path=out) for i in (1, 2))
    s.add_all([old, half, n1, n2]); s.commit(); I = dict(old=old.id, half=half.id, n1=n1.id, n2=n2.id)
g = lambda k: SessionLocal().get(Clip, I[k])  # noqa: E731
ok(meta.crosspost(I["n1"]).get("skipped") and not g("n1").meta_result, "lost login: the Short is not marked as failed")
ok(get_setting("meta_error") and len(told) == 1 and "connect again" in told[0], f"the owner is told once, in plain words ({len(told)})")
n = len(posts)
meta.post_due(); meta.crosspost(I["n2"]); meta.post_due()
ok(len(posts) == n and len(told) == 1, "while it is lost nothing is tried and nothing more is sent")
set_setting("meta_probe_at", (utcnow() - timedelta(hours=2)).isoformat() + "Z")
ok(not meta.login_ok() and get_setting("meta_error"), "hourly question: still lost")
good["v"] = True
ok(not meta.login_ok(), "asked at most once an hour")
meta.setup("USERTOKEN-abcdefghijklmnop")
ok(not get_setting("meta_error") and g("old").meta_result == {"threads": "T1"}, "connected again: Shorts that failed for the login wait again (Threads kept)")
ok(g("half").meta_result.get("facebook") == "FB9", "a Short that is on Facebook already is not posted again")
ok(meta.crosspost(I["n1"]).get("facebook"), "... and posting works")
set_setting("meta_error", "x"); set_setting("meta_probe_at", "")
ok(meta.login_ok() and not get_setting("meta_error"), "login comes back by itself: posting goes on")
ok(not meta.login_lost("Instagram could not process the video (ERROR)") and not meta.login_lost("SSL timeout"), "a video's own error is not a lost login")

# [review] one side refused alone does not stop the other; a pending Instagram post is never dropped; EXPIRED is started again once
set_setting("meta_error", ""); told.clear()
meta.httpx.post = lambda url, data=None, **k: fake_post(url, data) if "IG1" in url else R({"error": {"message": "(#200) Permissions error", "code": 200}})
meta.httpx.get = lambda url, params=None, **k: R({"status_code": "IN_PROGRESS", "data": []})
with SessionLocal() as s:
    q1, q2 = (Clip(project_id=1, start=0, end=30, aspect="9:16", status="uploaded", youtube_id=f"Q{i}", title=f"Q{i}", output_path=out) for i in (1, 2))
    s.add_all([q1, q2]); s.commit(); I.update(q1=q1.id, q2=q2.id)
meta.crosspost(I["q1"])
ok(not get_setting("meta_error") and g("q1").meta_result.get("ig_container"), "[review] Facebook refused alone: Instagram goes on")
meta.requeue_lost()
ok(g("q1").meta_result.get("ig_container"), "[review] a pending Instagram post is never dropped")
meta.httpx.get = lambda url, params=None, **k: R({"status_code": "FINISHED", "data": []})
meta._publish_ig(meta._cfg(), "t", (o := dict(g("q1").meta_result))); ok(o.get("instagram") == "IGPOST1", "[review] ... and is published")
ok(meta.login_lost(meta._why({"message": "(#10) Application does not have permission for this action", "code": 10})) and not meta.login_lost(meta._why({"message": "bad video", "code": 9004})),
   "[review] permission errors are known by Meta's code")
with SessionLocal() as s:
    c = s.get(Clip, I["q2"]); c.meta_result = {"ig_container": "OLD", "ig_at": "2026-12-01T00:00:00Z", "facebook_error": "Login refused: x", "threads": "T2"}; s.commit()
    s.query(Clip).filter(Clip.id != I["q2"]).update({"meta_done": True}); s.commit()
meta.httpx.get = lambda url, params=None, **k: R({"status_code": "EXPIRED"})
meta.crosspost, keep = (lambda *a, **k: {"skipped": "x"}), meta.crosspost
meta.post_due(); r1 = dict(g("q2").meta_result)
ok(r1 == {"threads": "T2", "ig_retry": True}, f"[review] an expired Instagram post that went nowhere is started again ({r1})")
meta.crosspost = keep
