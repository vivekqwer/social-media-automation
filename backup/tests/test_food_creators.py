"""Food creators for the permission inbox (branch food-creators): niche-aware discovery (on topic, most viewed, India
first, known / blocked skipped, YouTube budget kept), the Super Admin's pasted list (deduplicated), the big round,
a granted creator -> permission source for the niche's channel that takes their most viewed videos first, mails
still under the inbox's caps and switches."""
import json, os, sys, tempfile
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"; os.environ["APP_PASSWORD"] = "food-test-pass-44"
WT = os.environ.get("RS_WT", r"D:\food-creators")
sys.path.insert(0, WT)
from fastapi.testclient import TestClient
from app import main, permissions, creator_discovery as cd, youtube, telegram, jobs, gmail, quota, autopilot, acl, viral, niche_guard
from app.db import SessionLocal, Destination, Channel, set_setting, get_setting
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)
told = []
telegram.notify = lambda *a, **k: told.append(a[0] if a else "")
jobs.executor.submit = lambda fn, *a, **k: None
EMAILS_OFF = set()  # channel ids whose description shows no e-mail
permissions.lookup_emails = lambda ids, force=False, status=None: {i: i.lower()[:8] + "@example.org" for i in ids if i not in EMAILS_OFF}  # public e-mail in the description
permissions.submit_once = lambda fn: None  # the e-mail round is tested elsewhere (test_creator_email)
youtube.configured = lambda: True
gmail.connected_email = lambda: "me@example.com"
mails = []
gmail._signed_in = lambda: object()
gmail._deliver = lambda to, body, subject, svc=None: (mails.append((to, subject, body)), {"thread_id": "T%d" % len(mails), "message_id": "M"})[1]


def U(n):  # a 24-character channel id
    return ("UC" + n + "x" * 22)[:24]


def V(n):  # an 11-character video id
    return (n + "_" * 11)[:11]


VIDS = {}


def vid(i, title, ch, chid, views, dur="PT12M", cc=False, tags=None, pub="2026-10-01T10:00:00Z"):
    VIDS[V(i)] = {"id": V(i), "snippet": {"title": title, "channelTitle": ch, "channelId": chid, "publishedAt": pub,
                                          "tags": tags or [], "defaultAudioLanguage": "hi"},
                  "statistics": {"viewCount": str(views)}, "contentDetails": {"duration": dur},
                  "status": {"license": "creativeCommon" if cc else "youtube"}}
    return V(i)


F = {k: U(k) for k in ["f0", "f1", "f2", "f3", "f4", "f5", "cc", "sh", "few", "zee", "dec", "blk", "car", "fight", "v", "m1", "m2", "m3", "d1", "d2", "s1", "s2"]}
CHART = [vid("c1", "Famous Mumbai Vada Pav | Street Food India", "Vada Pav King", F["f0"], 2_000_000),
         vid("c2", "My big vlog day", "Vlogger", F["v"], 9_000_000)]
SEARCH = {
    "indian street food": [vid("a1", "Delhi Chole Bhature street food", "Chole Wala", F["f1"], 3_000_000),
                           vid("a2", "Chole bhature second", "Chole Wala", F["f1"], 500_000),
                           vid("b1", "Hyderabadi Biryani making | Indian Street Food", "Biryani Bros", F["f2"], 1_500_000),
                           vid("b2", "Kolkata Puchka", "Puchka Didi", F["f3"], 900_000, tags=["street food", "puchka", "kolkata"]),
                           vid("b3", "Amritsari Kulcha", "Kulcha Paaji", F["f4"], 800_000),
                           vid("b4", "Paneer tikka street food", "Paneer House", F["f5"], 700_000),
                           vid("x1", "Best momos street food", "CC Food", F["cc"], 5_000_000, cc=True),
                           vid("x2", "Momos in 30 seconds", "Shorty", F["sh"], 9_000_000, dur="PT45S"),
                           vid("x3", "Samosa street food", "Tiny Food", F["few"], 10_000),
                           vid("x4", "Street food biryani", "Zee Khana", F["zee"], 4_000_000),
                           vid("x5", "Dosa street food", "Declined Dosa", F["dec"], 4_000_000),
                           vid("x6", "Jalebi street food", "Blocked Jalebi", F["blk"], 4_000_000),
                           vid("x7", "Mahindra Thar car review", "Car Guy", F["car"], 4_000_000),
                           vid("x8", "Street fight in Delhi", "Fight Club", F["fight"], 2_000_000)],
    "mumbai street food": [vid("m1", "Mumbai Pav Bhaji street food", "Pav Bhaji Co", F["m1"], 1_200_000),
                           vid("m4", "Amritsari kulcha in Mumbai", "Kulcha Paaji", F["f4"], 600_000)],
    "delhi street food": [vid("m2", "Delhi Paratha Wali Gali street food", "Paratha Ji", F["m2"], 1_100_000)],
    "famous street food india": [vid("m3", "Famous Indian thali food", "Thali Ghar", F["m3"], 1_000_000)],
}
DESC = {F["f2"]: "Business enquiries: biryanibros@gmail.com", F["f5"]: "Contact: paneerhouse@gmail.com",
        F["m1"]: "collab pavbhajico@gmail.com"}
HANDLES = {"@seedtwo": F["s2"]}
UPLOADS = {F["s1"]: [vid("s1a", "Lucknow Tunday Kebab street food", "Seed One", F["s1"], 2_000_000),
                     vid("s1b", "Kebab short", "Seed One", F["s1"], 5_000_000, dur="PT50S"),
                     vid("s1c", "My car vlog", "Seed One", F["s1"], 9_000_000)],
           F["s2"]: [vid("s2a", "My daily vlog", "Seed Two", F["s2"], 1_000_000)],
           F["f2"]: [vid("p1", "New biryani street food", "Biryani Bros", F["f2"], 50_000, pub="2026-11-25T10:00:00Z"),
                     vid("p2", "Famous biryani street food india", "Biryani Bros", F["f2"], 3_000_000, pub="2025-06-01T10:00:00Z"),
                     vid("p3", "Biryani short", "Biryani Bros", F["f2"], 9_000_000, dur="PT40S"),
                     vid("p4", "GTA 6 gameplay", "Biryani Bros", F["f2"], 8_000_000),
                     vid("p5", "Hyderabad haleem street food", "Biryani Bros", F["f2"], 900_000, pub="2026-10-01T10:00:00Z")]}
calls = []


class Q:
    def __init__(self, kind): self.kind = kind
    def list(self, **k):
        self.k = k; calls.append((self.kind, k)); return self
    def execute(self):
        k = self.k
        if self.kind == "videos":
            if k.get("chart"):
                return {"items": CHART and [VIDS[i] for i in CHART]}
            return {"items": [VIDS[i] for i in k["id"].split(",") if i in VIDS]}
        if self.kind == "search":
            if k.get("type") == "channel":
                return {"items": []}
            return {"items": [{"id": {"videoId": i}} for i in SEARCH.get(k.get("q"), [])]}
        if self.kind == "playlistItems":
            cid = "UC" + k["playlistId"][2:]
            return {"items": [{"contentDetails": {"videoId": i}} for i in UPLOADS.get(cid, [])]}
        if k.get("forHandle"):
            h = HANDLES.get(k["forHandle"])
            return {"items": [{"id": h}] if h else []}
        return {"items": [{"id": i, "snippet": {"title": i, "description": DESC.get(i, "")}} for i in k["id"].split(",")]}


class YT:
    def videos(self): return Q("videos")
    def search(self): return Q("search")
    def channels(self): return Q("channels")
    def playlistItems(self): return Q("playlistItems")


youtube.client = lambda *a, **k: YT()
searches = lambda: [c for c in calls if c[0] == "search" and c[1].get("type") == "video"]

with TestClient(main.app) as tc:
    tc.post("/api/login", json={"username": "admin", "password": "food-test-pass-44"})
    with SessionLocal() as s:
        s.add(Destination(channel_id="UCfoody", name="Foody", token="x")); s.add(Destination(channel_id="UCother", name="Other", token="x")); s.commit()
    set_setting("main_dest", "2")  # the main channel has no niche: discovery works for Foody (dest 1)
    ok(acl.DEFAULT.get("creators.discover") is True, "switch creators.discover exists, default ON (customers' copies too)")
    rules = {(m, p): r for m, p, r, _t in acl.ROUTES}
    ok(rules.get(("POST", "/api/admin/creators/seed")) == acl.SUPER and rules.get(("POST", "/api/admin/creators/discover")) == acl.SUPER
       and rules.get(("GET", "/api/permissions/discovery")) == "creators.discover", "new routes are in acl.ROUTES (Super Admin / switch)")
    ok(cd.niche_now() is None and tc.get("/api/permissions/discovery").json()["niche"] is None, "no niche yet: nothing to discover")
    r = tc.post("/api/admin/niche-guard", json={"dest_id": 1, "words": "Indian street food"})
    n = cd.niche_now()
    ok(n and n["dest_id"] == 1 and n["food"] and n["about"] == "Indian street food" and "indian street food" in n["queries"],
       "Foody's niche words -> food discovery for dest 1 (not the main channel)")
    ok(cd.on_topic(n, "Mumbai Street Food | Vada Pav") and not cd.on_topic(n, "GTA 6 gameplay")
       and not cd.on_topic(n, "Street fight in Delhi") and not cd.on_topic(n, ""), "on topic: food words only ('street' alone is not food)")
    # known and blocked creators
    permissions._save({F["dec"]: {"channel_id": F["dec"], "name": "Declined Dosa", "url": "u", "status": "declined", "added": "2026-11-01"}})
    set_setting("strike_blocked", json.dumps({F["blk"]: {"name": "Blocked Jalebi", "url": "u", "at": "x", "case": 1}}))
    # sending by itself is on (before the creators come), Gmail connected
    set_setting(permissions.AUTO_KEY, "1"); set_setting(permissions.SINCE_KEY, "2026-01-01T00:00:00Z")

    EMAILS_OFF.add(F["f4"])  # f4 shows no public e-mail: not added (only creators that can be mailed)
    new = tc.post("/api/permissions/refresh").json()
    ids = [c["channel_id"] for c in new]
    L = {c["channel_id"]: c for c in tc.get("/api/permissions").json()}
    ok(len(new) == 5, f"daily round: 5 new creators (got {len(new)})")
    ok(set(ids) <= {F[k] for k in ["f0", "f1", "f2", "f3", "f4", "f5"]}, "only on-topic popular food creators added")
    ok(not ({F[k] for k in ["cc", "sh", "few", "zee", "dec", "blk", "car", "fight", "v"]} & set(L) - {F["dec"]}),
       "skipped: CC, Shorts, few views, label, declined, strike-blocked, car review, 'street fight', off-topic vlog")
    ok(F["f0"] in ids, "the free trending list is used first (no search for it)")
    ok(F["f2"] in ids and F["f5"] in ids and F["f4"] not in ids, "public e-mail first, then views (f4 waits)")
    ok(len(searches()) == 1 and searches()[0][1]["order"] == "viewCount" and searches()[0][1]["regionCode"] == "IN"
       and searches()[0][1]["q"] == "indian street food", "one search: most viewed, India, 'indian street food'")
    c = L[F["f1"]]
    ok(c["video_id"] == V("a1") and c["views"] == 3_000_000, "one creator = their most viewed matching video")
    ok(c["found_by"] == "daily" and c["dest_id"] == 1 and c["niche"] and c["mail_about"] == "Indian street food", "creator remembers niche + channel")
    ok("Delhi Chole Bhature street food" in c["message"] and "Indian street food" in c["message"] and "link" in c["message"]
       and "Chole Wala" in c["message"], "mail names the exact food video, offers credit + link")
    ok(c["message"] == permissions.compose("Chole Wala", c["video_title"], F["f1"], "Indian street food")[1], "mail = existing templates")
    permissions.rewrite_unsent()
    ok("Indian street food" in permissions._load()[F["f1"]]["message"], "rewriting unsent mails keeps the niche wording")
    again = tc.post("/api/permissions/refresh").json()
    ok(again == [] and len(searches()) == 1, "same day again: nothing more (5 a day), no search")
    set_setting(cd.ONCE_KEY, json.dumps({"at": "test"}))  # the one big round is tested at the end
    ok(cd.discovery_due() is None, "the 2-hourly round does nothing once today's round is done")
    st = tc.get("/api/permissions/discovery").json()
    ok(st["found_today"] == 5 and st["searches_today"] == 1 and st["channel"] == "Foody", "dashboard status: found today / searches")

    # mails: switch, caps, 2-hour gap
    permissions.set_email(F["f1"], "cholewala@gmail.com")  # typed by hand -> trusted
    first = permissions.auto_send_due()
    ok(first is not None and len(mails) == 1, "one mail goes out by itself (switch on, Gmail connected)")
    ok(permissions.auto_send_due() is None and len(mails) == 1, "never a second within 2 hours")
    set_setting(permissions.LAST_KEY, "2026-01-01T00:00:00Z")
    set_setting(permissions.AUTO_KEY, "0")
    ok(permissions.auto_send_due() is None and len(mails) == 1, "switch off: nothing by itself")
    set_setting(permissions.AUTO_KEY, "1")
    from app.db import utcnow
    set_setting("gmail_sent:" + utcnow().strftime("%Y-%m-%d"), str(gmail.MAX_PER_DAY))
    ok(permissions.auto_send_due() is None and len(mails) == 1, "daily cap reached: nothing more")
    set_setting("gmail_sent:" + utcnow().strftime("%Y-%m-%d"), "1")
    p0 = permissions.paused
    permissions.paused = lambda: {"why": "x"}
    ok(permissions.auto_send_due() is None, "paused (Gmail problem): nothing")
    permissions.paused = p0

    # YouTube budget kept for uploads
    day_key = "quota:" + quota._pt_day()
    before = get_setting(day_key)
    set_setting(day_key, str(quota.DAILY_UNITS - 50))
    res = cd.discover(limit=25, searches=4, how="test")
    ok(len(searches()) == 1 and res["searched"] == [] and res["note"], "budget used up: no search at all (" + res["note"][:60] + ")")
    set_setting(day_key, before or "0")

    EMAILS_OFF.discard(F["f4"])  # f4 now has one
    # the Super Admin's big round: up to 25, every search only while the search budget allows
    r = tc.post("/api/admin/creators/discover", json={"limit": 25, "searches": 4}).json()
    added = set(r["added"])
    L = {c["channel_id"]: c for c in tc.get("/api/permissions").json()}
    ok(r["searched"][:3] == ["mumbai street food", "delhi street food", "famous street food india"], "big round: next queries in turn " + str(r["searched"]))
    ok(len(r["searched"]) == 4, "discovery may use one search on top of the 400-unit topic budget (4 searches)")
    ok(cd.search_block(), "a 5th search is refused: the search budget (400 + discovery's own 100) is used")
    ok({F["m1"], F["m2"], F["m3"], F["f4"]} <= set(L) and all(L[x]["found_by"] == "Super Admin round" for x in (F["m1"], F["m2"], F["m3"])),
       "big round adds the new food creators (f4 now too)")
    ok(len(r["added"]) == 4 and L[F["f1"]]["found_by"] == "daily", "nobody added twice")

    # pasted list
    seed_text = "\n".join([f"https://www.youtube.com/channel/{F['s1']}", f"https://www.youtube.com/channel/{F['s1']}/", F["s1"], "@seedtwo",
                           f"https://www.youtube.com/channel/{F['f0']}", "Some Food Channel"])
    r = tc.post("/api/admin/creators/seed", json={"channels": seed_text}).json()
    L = {c["channel_id"]: c for c in tc.get("/api/permissions").json()}
    why = {x["q"]: x["why"] for x in r["skipped"]}
    ok(len(r["added"]) == 2 and F["s1"] in L and F["s2"] in L, "pasted list: 2 creators added " + str(r["added"]))
    ok(L[F["s1"]]["video_id"] == V("s1a") and L[F["s1"]]["found_by"] == "seed", "seed: their most viewed FOOD video (not the Short, not the car vlog)")
    ok(L[F["s2"]]["video_id"] == V("s2a"), "seed: no food video -> their most viewed one")
    ok(len(r["skipped"]) == 3 and any("twice" in w for w in why.values()) and any("already" in w for w in why.values())
       and any("link or @handle" in w for w in why.values()), "seed dedupes (twice / known) and needs a link when no search fits: " + str(why))
    ok(tc.post("/api/admin/creators/seed", json={"channels": " , "}).status_code == 400, "empty list refused")

    # a creator says yes -> permission source for Foody, most viewed first
    set_setting("posts_per_day", json.dumps({"n": 5, "times": "09:00, 12:00, 15:00, 18:00, 21:00", "tz_offset": -330}))
    g = permissions.grant(F["f2"], "Email reply from biryanibros@gmail.com on 29 Nov: yes go ahead")
    with SessionLocal() as s:
        ch = s.get(Channel, g["source_id"])
        ok(ch.kind == "channel" and ch.mode == "permission" and ch.destination_id == 1 and ch.pick == "popular" and ch.clip_len == 20
           and ch.post_times == "09:00, 12:00, 15:00, 18:00, 21:00", "granted -> permission source for Foody (dest 1), most viewed first, 20 s, 5 a day")
        chid = ch.id
    order = cd.popular_video_ids(f"https://www.youtube.com/channel/{F['f2']}", set(), 8, 1)
    ok(order == [V("p2"), V("p5"), V("p1")], "popular order: most viewed food videos first (no Shorts, no off-topic) " + str(order))
    ok(cd.popular_video_ids(f"https://www.youtube.com/channel/{F['f2']}", {V("p2")}, 8, 1)[0] == V("p5"), "used videos are skipped")
    processed = []
    autopilot._process_video = lambda s, ch, v, log, mode=None, note=None: (processed.append(v), True)[1]
    autopilot.run_channel(chid)
    ok(processed[:2] == [V("p2"), V("p5")], "the source clips their most viewed videos first " + str(processed))

    # viral picks follow the niche
    board = {"videos": {V("c2"): {"video_id": V("c2"), "title": "My big vlog day", "channel": "Vlogger", "channel_id": F["v"],
                                  "views": 9_000_000, "duration": 600, "cc": False, "gain": 100, "tags": []},
                        V("vf"): {"video_id": V("vf"), "title": "Indore Sarafa street food night", "channel": "CC Indore", "channel_id": U("ccind"),
                                  "views": 400_000, "duration": 600, "cc": True, "gain": 50, "tags": []}}, "shorts": {}}
    set_setting("viral:" + viral.today(), json.dumps(board))
    picks = viral.pick_today()
    ok([p["video_id"] for p in picks] == [V("vf")], "viral picks follow the niche: only the food video is picked")

    # switch off -> old behaviour
    acl_feature = acl.feature
    acl.feature = lambda k: False if k == "creators.discover" else acl_feature(k)
    ok(cd.niche_now() is None, "switch off: no niche discovery")
    acl.feature = acl_feature
    ok(any("creator(s) in the permission inbox" in m for m in told), "owner told on Telegram")

    # the owner's one big round: waits while no search fits, then runs once by itself (2-hourly round)
    set_setting(cd.ONCE_KEY, "")
    ok(not (cd.discovery_due() or {}).get("added") and not get_setting(cd.ONCE_KEY), "one-time round waits for the search budget (tried again later)")
    SEARCH["food vlog hindi"] = [vid("o1", "Indian food vlog: Lucknow biryani", "Lucknowi Zaika", U("o1"), 1_300_000)]
    for q_ in list(cd.FOOD_QUERIES) + ["street food", "kolkata street food", "famous food india", "hyderabad street food"]:
        SEARCH[q_] = list(SEARCH.get(q_, [])) + SEARCH["food vlog hindi"]  # whichever query the rotation reaches finds it
    set_setting("quota-search:" + quota._pt_day(), "0")
    r = cd.discovery_due()
    ok(r and r["added"] == ["Lucknowi Zaika"] and get_setting(cd.ONCE_KEY), "one-time big round ran by itself once the budget allowed")
    ok(cd.discovery_once() is None, "...and never again")
