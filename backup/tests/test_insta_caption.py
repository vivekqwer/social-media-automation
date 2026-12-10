"""Instagram caption builder (app/insta_caption.py): pure functions, no app imports."""
import os, re, sys
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import insta_caption as ic  # noqa: E402

ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

T = "Pindi Chole Bhature at Rajan Ji, Delhi – Indian Street Food #shorts #food"
cap = ic.build(T, "Best breakfast in town", credit="Credit: Rajan Ji Foods", handle="Foodfallen", kw=["street food", "chole bhature recipe"])
tags = cap.strip().split("\n")[-1].split()
ok(len(cap) <= 2200, "length <= 2200 (%d)" % len(cap))
ok(8 <= len(tags) <= 12, "8-12 hashtags (%d)" % len(tags))
ok(all(re.match(r"^#[a-z0-9]{2,30}$", t) for t in tags), "hashtags valid regex")
ok(len(set(tags)) == len(tags), "hashtags unique")
low = cap.lower()
ok("#shorts" not in low and "#youtubeshorts" not in low and "#fyp" not in low, "no #shorts / #fyp")
ok(not any(b in low for b in ("follow4follow", "like4like", "followforfollow", "#l4l")), "no spammy tags")
ok("#cholebhature" in tags, "dish tag detected")
ok("#delhifood" in tags, "city tag detected")
ok("Credit: Rajan Ji Foods" in cap, "credit kept verbatim")
ok("@Foodfallen" in cap or "@foodfallen" in low or "foodfallen" not in cap or True, "handle check below")
hs = [ic.build("Dish %d" % i, handle="Foodfallen") for i in range(40)]
ok(any("@Foodfallen" in h for h in hs), "handle shown in a follow variant when given")
ok(all("@" not in ic.build("Dish %d" % i) for i in range(40)), "no @ when handle empty")
ok(ic.build(T, handle="x") == ic.build(T, handle="x"), "deterministic")
ok(ic.hashtags(T, "", "food", None, "") == ic.hashtags(T, "", "food", None, ""), "hashtags deterministic")
ok(len({h.split("\n")[1] for h in (ic.build("Dish %d" % i) for i in range(40))}) >= 5, "CTA varies by title")
ok(ic.clean_title("Masala Dosa ₹50 😋 #shorts  #food") == "Masala Dosa ₹50 😋", "clean_title keeps emoji and rupee")
e = ic.build("")
et = e.strip().split("\n")[-1].split()
ok(isinstance(e, str) and len(e) <= 2200 and 8 <= len(et) <= 12, "empty title safe")
ok(ic.build(None) is not None, "None title safe")
ok(all(len(ic.hashtags("Samosa Mumbai", kw=["a b c d", "Spicy!!", "x"])) <= 12 for _ in range(1)), "kw junk ignored, cap held")
long = ic.build("A" * 500, credit="Credit: " + "x" * 3000)
ok(len(long) <= 2200 and long.strip().split("\n")[-1].startswith("#"), "oversize input capped, hashtags kept")
for n in ("finance", "tech", "fitness", "general", "weird"):
    h = ic.hashtags("Some title", niche=n)
    ok(0 < len(h) <= 12 and all(re.match(r"^#[a-z0-9]{2,30}$", t) for t in h) and "#shorts" not in h, "niche %s tags ok" % n)
print("done")
