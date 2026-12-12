"""Scheduled videos on YouTube get category People & Blogs and #shorts in the daily update (same call, no extra unit)."""
import os, sys, tempfile
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, youtube, db  # noqa: E402,F401
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

def fake(snip):
    sent = []
    class V:
        def list(self, **k):
            class R:
                def execute(s): return {"items": [{"snippet": dict(snip), "status": {"privacyStatus": "private", "publishAt": "2026-12-08T10:00:00Z"}}]}
            return R()
        def update(self, **k):
            sent.append(k["body"])
            class R:
                def execute(s): return {}
            return R()
    class Y:
        def videos(self): return V()
    youtube.comment_client = lambda did: Y()
    return sent

sent = fake({"title": "Barule for 10", "description": "d", "categoryId": "24", "tags": ["old"]})
r = youtube.set_tags(1, "v", ["new"])
sn = sent[0]["snippet"]
ok(sn["categoryId"] == "22", "Entertainment becomes People & Blogs")
ok(sn["title"] == "Barule for 10 #shorts" and r["title"] == sn["title"], "#shorts added to the title")
ok(sn["tags"] == ["old", "new"], "old tags stay")
sent = fake({"title": "X #Shorts", "description": "d", "categoryId": "26", "tags": []})
youtube.set_tags(1, "v", [])
ok(sent[0]["snippet"]["categoryId"] == "26" and sent[0]["snippet"]["title"] == "X #Shorts", "a hand-picked category and an existing #shorts stay")
sent = fake({"title": "A" * 95, "description": "d", "categoryId": "24"})
youtube.set_tags(1, "v", [])
ok(sent[0]["snippet"]["title"] == "A" * 95, "a title too long for the hashtag is not changed")
sent = fake({"title": "Mine", "description": "d", "categoryId": "24"})
youtube.set_tags(1, "v", [], edit_title=False)
ok(sent[0]["snippet"]["title"] == "Mine", "a hand-edited title is left alone")
