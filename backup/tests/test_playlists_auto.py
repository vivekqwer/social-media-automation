"""The food channel's four playlists, made and filled by themselves (app/playlists_auto.py)."""
import os, sys, tempfile
from datetime import timedelta
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, playlists_auto as pa, creator_discovery, quota, youtube, comments, db  # noqa: E402,F401
from app.db import SessionLocal, Clip, Project, Destination, utcnow  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

ok(pa.pick("Soft Idli Recipe - South Indian Breakfast") == "Easy Recipes", "recipe -> Easy Recipes")
ok(pa.pick("Pindi Chole Bhature at Rajan Ji, Delhi") == "Indian Street Food", "plain street food -> Indian Street Food")
ok(pa.pick("Helicopter Bhel of Mumbai") == "Desi Snacks", "bhel -> Desi Snacks")
ok(pa.pick("You Won't Believe This Street Food") == "Viral Food", "viral wording -> Viral Food")

with SessionLocal() as s:
    dest = Destination(name="T"); s.add(dest); s.flush()
    p = Project(url="u", video_id="v1", title="t", channel="c", mode="cc"); s.add(p); s.flush()
    now = utcnow()
    mk = lambda t, off, st="uploaded", vid=None: Clip(project_id=p.id, start=0, end=20, status=st, destination_id=dest.id, title=t,
                                                     youtube_id=vid, publish_at=now + timedelta(hours=off))
    s.add_all([mk("Idli Recipe", 5, vid="a1"), mk("Chole Bhature Delhi", 10, vid="a2"), mk("Far future", 24 * 10, vid="a3"),
               mk("Not uploaded", 3, "queued")]); s.commit()
    did = dest.id
made, added = [], []
class Req:
    def __init__(s, v): s.v = v
    def execute(s): return s.v
class PL:
    def list(s, **k): return Req({"items": [{"id": "PL_existing", "snippet": {"title": "Easy Recipes"}}]})
    def insert(s, **k): made.append(k["body"]["snippet"]["title"]); return Req({"id": "PL_" + k["body"]["snippet"]["title"]})
class PI:
    def insert(s, **k): added.append((k["body"]["snippet"]["playlistId"], k["body"]["snippet"]["resourceId"]["videoId"])); return Req({})
class Y:
    def playlists(s): return PL()
    def playlistItems(s): return PI()
youtube.comment_client = lambda i: Y()
comments.uploads_waiting = lambda: 0
quota.can_update = lambda n=0: True
quota.spend = lambda *a, **k: None
from app import niche_guard
P = {"label": "Indian food", "stems": niche_guard._stems("food street kebab burger biryani chaat"), "typical": set(), "indian": True}
creator_discovery.niche_now = lambda: {"food": True, "dest_id": did, "prof": P}
r = pa.playlists_due()
ok(sorted(made) == ["Desi Snacks", "Indian Street Food", "Viral Food"], "the 3 missing playlists are made, the existing one reused: " + str(made))
ok(sorted(added) == [("PL_Indian Street Food", "a2"), ("PL_existing", "a1")] or sorted(added) == sorted([("PL_existing", "a1"), ("PL_Indian Street Food", "a2")]), "two near videos added to the right playlists: " + str(added))
ok(r["added"] == 2, "result counts: " + str(r))
added.clear(); made.clear()
r = pa.playlists_due()
ok(not added and not made, "a second round adds nothing twice and makes nothing twice")
with SessionLocal() as s:
    p2 = Project(url="u", video_id="v2", title="McDonald's Burgers: Fast Food or Slow Poison?", channel="c", mode="cc"); s.add(p2); s.flush()
    s.add(Clip(project_id=p2.id, start=0, end=20, status="uploaded", destination_id=did, title="McDonald Burgers", tags=["food"],
               youtube_id="off1", publish_at=utcnow() - timedelta(days=1))); s.commit()
added.clear()
pa.playlists_due()
ok(not any(v == "off1" for _, v in added), "an off-topic video is not put in a playlist")
creator_discovery.niche_now = lambda: {"food": False, "dest_id": did}
ok(pa.playlists_due().get("skipped") == "not a food channel", "only a food channel")

# ---- a playlist deleted in Studio: saved ids are forgotten, the clip is not blamed
from app.db import get_setting
with SessionLocal() as s:
    s.add(Clip(project_id=s.query(Project).first().id, start=0, end=20, status="uploaded", destination_id=did, title="Idli Recipe two",
               youtube_id="b1", publish_at=utcnow() - timedelta(hours=2))); s.commit()
class PI2:
    def insert(s, **k):
        class R:
            def execute(s2): raise Exception("HttpError 404 playlistNotFound: playlist")
        return R()
class Y2:
    def playlists(s): return PL()
    def playlistItems(s): return PI2()
youtube.comment_client = lambda i: Y2()
creator_discovery.niche_now = lambda: {"food": True, "dest_id": did, "prof": P}
r3 = pa.playlists_due()
print(r3)
with SessionLocal() as s:
    c = s.query(Clip).filter(Clip.youtube_id == "b1").one()
    ok(not (c.kw or {}).get("playlist_fail") and not (c.kw or {}).get("playlist"), "a missing playlist is not counted against the clip")
ok(not get_setting(f"playlists:{did}"), "saved playlist ids are forgotten when a playlist is gone")
