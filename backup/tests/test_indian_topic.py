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

# ---------------------------------------------------------------- 16 Dec 2026: the rule never ran live (a backspace character in its pattern)
import pathlib, re as _re  # noqa: E402
from app import db as _db  # noqa: E402
from app.db import SessionLocal as _S, Destination as _D, Channel as _C  # noqa: E402
_db.Base.metadata.create_all(_db.engine)
with _S() as s:
    d_ = _D(name="Foody"); s.add(d_); s.flush()
    s.add(_C(kind="topic", query="breakfast recipes south indian delhi", auto=True, destination_id=d_.id)); s.commit()
    ng.set_words(d_.id, "indian food, street food, recipe, cooking, curry, cook, dish, egg, pizza")
    LP = ng.profile(s, d_.id)
ok(LP["indian"] is True, "a channel with the words 'indian food' is an Indian-food channel (from its real settings)")
off = lambda t, tags=(), mode="cc": bool(ng.why_off(LP, t, list(tags), None, mode))  # noqa: E731
for t, tg in [("Vietnam Visa for Indians & Vietnam Visa Approval Letter", ["vietnam visa", "delhi to vietnam"]),
              ("Kai Cenat's GF GiGi COOKS Dezz & EXPOSES Receipts", ["dee shanell", "gigi dezz"]),
              ("Steph Curry DRAGS NBA Players For DISSING His Wife", ["steph curry ayesha", "girl reactions"]),
              ("West Bengal New Quarantine Rules | Kolkata Airport New Rules", ["domestic flight", "india domestic flight"]),
              ("Best Kebabs In Dubai at Al Ustad Special Kebab", ["dubai", "street food"])]:
    ok(off(t, tg), f"off topic: {t[:40]}")
for t, tg, m in [("Himachal Ki Traditional Dish DUDUNJ", ["recipe"], "cc"), ("Snowfall hua aur banaaye white sauce pasta", ["recipe", "cooking"], "cc"),
                 ("Most Unique Biggest Egg Appe", [], "cc"), ("Chicken Curry Recipe Delhi Style", [], "cc"),
                 ("Supremely Talented Munna Serves Pizza", ["food"], "permission"), ("Most Clean Indian Street Food | Kolhapur", [], "cc")]:
    ok(not off(t, tg, m), f"kept: {t[:40]}")
bad = [str(f) for f in pathlib.Path(ng.__file__).parent.glob("*.py") if _re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", f.read_text(encoding="utf-8"))]
ok(not bad, f"no hidden control characters in the code {bad}")
import json as _j  # noqa: E402
from app.db import set_setting as _ss, get_setting as _gs, utcnow as _u  # noqa: E402
called = []; ng.purge = lambda **k: called.append(k); ng.hide_uploaded = lambda *a: {}
_ss(ng.PURGE_KEY, _j.dumps({"at": "2026-11-27T10:00:00", "also": []})); ng.guard_due()
ok(not called and not _gs(ng.PURGE_KEY), "an old delete order never deletes clips parked later")
_ss(ng.PURGE_KEY, _j.dumps({"at": _u().isoformat(), "also": []})); ng.guard_due()
ok(len(called) == 1, "a new order of the owner still runs")
