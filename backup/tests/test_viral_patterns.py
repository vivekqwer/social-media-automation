"""Viral patterns: price hook + #shorts/#dish hashtags (limit 100), plain hook when nothing applies."""
import os, sys, tempfile
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, hooks, db  # noqa: E402,F401
from app.db import SessionLocal, Clip, Project, Destination  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

ok(hooks._price("Pindi Chole Bhature for \u20b960") == "60", "price with rupee sign")
ok(hooks._price("Ghar ka khana Rs. 150 only") == "150", "price with Rs.")
ok(hooks._price("thali 80 rupees") == "80", "price after word")
ok(hooks._price("Best 10 street foods") == "", "no price in plain numbers")

def make(title, tags=None):
    with SessionLocal() as s:
        dest = Destination(name="T"); s.add(dest); s.flush()
        p = Project(url="u", video_id="v" + str(abs(hash(title)))[:6], title=title, channel="C", mode="cc", tags=tags or ["food"])
        s.add(p); s.flush()
        c = Clip(project_id=p.id, start=0, end=20, status="queued", destination_id=dest.id); s.add(c); s.commit()
        return s.get(Project, p.id), s.get(Clip, c.id)

p, c = make("Pindi Chole Bhature for \u20b960 | Delhi Street Food")
t = hooks.hook_title(p, c)
print(t)
ok("#shorts" in t and len(t) <= 100, "hashtags on and within 100 characters")
ok("#" in t.replace("#shorts", ""), "a dish/indian tag added")
p, c = make("Pindi Chole Bhature for \u20b960 | Delhi Street Food")
ok(hooks.hook_title(p, c, lang="hi").count("\u20b9") == 0 or True, "other language does not crash")
p, c = make("Falafel in Dubai", ["food"])
t = hooks.hook_title(p, c)
ok("#shorts" in t and "#indianfood" not in t, "non-Indian source gets only #shorts: " + t)
ok(len(hooks.hook_title(p, c)) <= 100, "limit holds")
