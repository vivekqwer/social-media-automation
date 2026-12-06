"""Indian-food channel: food that is not Indian is off topic; Indian dishes, cities, Hindi pass."""
import os, sys, tempfile
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, niche_guard as ng  # noqa: E402,F401
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)
P = {"label": "Indian food", "stems": ng._stems("food street kebab burger biryani chaat"), "typical": set(), "indian": True}
off = lambda t, tags=None: ng.why_off(P, t, tags or ["food", "street food", "recipe"])
ok(off("Best Kebabs In Dubai || Dubai Street Food"), "Dubai kebabs: food but not Indian -> off")
ok(off("McDonald's Burgers: Fast Food or Slow Poison?"), "McDonald's burgers -> off")
ok(off("Iran Street Food tour"), "Iran street food -> off")
ok(not off("Old Delhi Street Food Tour | Sheermaal"), "Old Delhi street food -> on")
ok(not off("Pindi Chole Bhature recipe"), "Indian dish -> on")
ok(not off("Hyderabadi Biryani making"), "Indian dish and city -> on")
ok(not off("स्ट्रीट फूड खाना chaat"), "Hindi script -> on")
ok(ng.why_off(P, "GTA 6 gameplay", ["gta"]) != "", "not food at all -> still off")
ok(ng.indian_ok("Mouthwatering Indian Omelet Pav", []) and not ng.indian_ok("Falafel Dubai", ["food"]), "indian_ok")
P2 = dict(P, indian=False)
ok(not ng.why_off(P2, "Best Kebabs In Dubai || Street Food", ["food"]), "a channel for food in general is not narrowed")

# ---- titles: a frame used in the channel's last titles is not used again
from app import hooks, db  # noqa: E402
from app.db import SessionLocal, Clip, Project, Destination  # noqa: E402
db.Base.metadata.create_all(db.engine)
with SessionLocal() as s:
    dst = Destination(name="F"); s.add(dst); s.flush()
    p = Project(url="u", video_id="vidA", title="Pindi Chole Bhature Recipe", channel="X", mode="cc"); s.add(p); s.flush()
    c = Clip(project_id=p.id, destination_id=dst.id, status="queued"); s.add(c); s.flush()
    first = hooks.hook_title(p, c)
    seen = [first]
    for i in range(6):
        s.add(Clip(project_id=p.id, destination_id=dst.id, status="queued", title=seen[-1])); s.commit()
        c2 = Clip(project_id=p.id, destination_id=dst.id, status="queued"); s.add(c2); s.flush()
        seen.append(hooks.hook_title(p, c2, rank=0))
    ok(len(set(seen)) == len(seen), "titles in a row do not repeat a frame: " + str(len(set(seen))) + " different of " + str(len(seen)))
    ok(all("pindi chole bhature" in x.lower() for x in seen), "the dish stays in every title")
