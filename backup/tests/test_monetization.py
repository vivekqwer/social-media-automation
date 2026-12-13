"""Monetization page (app/monetization.py): progress math, the one-time 'reached' notification, the weekly rules check
(regex, Claude, 'uncertain = no change'), earnings, the page switch and tenant isolation. No network: YouTube, the help
page and Anthropic are fakes."""
import json, os, sys, tempfile, types
from datetime import timedelta
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ.pop("ANTHROPIC_API_KEY", None)
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\integ-final"))
import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from app import main, acl, auth, tenant, youtube, telegram, monetization as mo, stats  # noqa: E402
from app.db import SessionLocal, Destination, ChannelStat, VideoStat, get_setting, set_setting, utcnow  # noqa: E402
from app import db  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)

sent = []
telegram.notify = lambda text, *a, **k: sent.append((tenant.current(), text))
auth.rate_limited = lambda ip, kind="owner": False
stats.sync_all = lambda: {}
stats.sync_all_watch_time = lambda max_age_minutes=0: {}
httpx.post = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no network"))

# ---------- fake YouTube Analytics: rows by content type, per window length ----------
AN = {"shorts90": 4_000_000, "shorts28": 2_000_000, "long365min": 60 * 1500, "long28min": 60 * 280}
REV = {"days": [], "videos": []}
calls = {"an": 0}


class Q:
    def __init__(self, k): self.k = k

    def execute(self):
        k = self.k
        if k.get("metrics") == "estimatedRevenue":
            return {"columnHeaders": [{"name": "day"}, {"name": "estimatedRevenue"}], "rows": REV["days"]}
        if k.get("dimensions") == "video":
            return {"columnHeaders": [{"name": "video"}, {"name": "estimatedRevenue"}, {"name": "views"}], "rows": REV["videos"]}
        calls["an"] += 1
        from datetime import date
        days = (date.fromisoformat(k["endDate"]) - date.fromisoformat(k["startDate"])).days
        sh = {90: AN["shorts90"], 28: AN["shorts28"], 365: AN["shorts90"] * 3}[days]
        lm = {90: AN["long365min"] // 4, 28: AN["long28min"], 365: AN["long365min"]}[days]
        return {"columnHeaders": [{"name": "creatorContentType"}, {"name": "views"}, {"name": "estimatedMinutesWatched"}],
                "rows": [["shorts", sh, sh // 10], ["videoOnDemand", 5000, lm]]}


class YA:
    def reports(self): return types.SimpleNamespace(query=lambda **k: Q(k))


NO_SCOPE = set()  # (tenant, dest) without the Analytics scope


def fake_an(did):
    if (tenant.current(), did) in NO_SCOPE:
        raise youtube.NeedsReconnect()
    return YA()


youtube.analytics_client = fake_an
SCOPES = {}
youtube.login_scopes = lambda did: SCOPES.get((tenant.current(), did), [youtube.ANALYTICS_SCOPE])
youtube.monetary_client = lambda did: YA()

# ---------- 1. the progress math on its own ----------
t = mo.SEED["tiers"][0]
m = {"subscribers": {"value": 500, "rate": 10, "status": "ok"}, "uploads_90d": {"value": 3, "rate": 1, "status": "ok"},
     "watch_hours_365d": {"value": 2000, "rate": 1, "status": "ok"}, "shorts_views_90d": {"value": 9_000_000, "rate": 200_000, "status": "ok"}}
p = mo.tier_progress(t, m)
ok(p["required"][0]["pct"] == 50 and p["path_pct"] == [50, 90] and p["pct"] == 50 and not p["eligible"],
   f"tier % = the weakest required part, and the best path: {p['pct']} {p['path_pct']}")
ok(p["required"][0]["eta_days"] == 50 and "estimate" in p["required"][0]["eta"].lower(), "days to go: (1000-500)/10 a day, labelled an estimate")
ok(p["paths"][0][0]["eta_days"] is None and "levels off" in p["paths"][0][0]["eta"], "a rolling window that levels off below the target gets no date")
ok(p["paths"][1][0]["eta_days"] == 5, "Shorts: (10M - 9M) / 200k a day = 5 days")
m2 = {**m, "watch_hours_365d": {"value": None, "rate": None, "status": "reconnect"}, "subscribers": {"value": 1500, "rate": 0, "status": "ok"},
      "shorts_views_90d": {"value": 12_000_000, "rate": 1, "status": "ok"}}
p2 = mo.tier_progress(t, m2)
ok(p2["eligible"] and p2["pct"] == 100 and "connected again" in p2["paths"][0][0]["eta"] and p2["paths"][0][0]["pct"] == 0,
   "one path at 100% is enough; a metric without its scope says 'connect again', never a guess")
ok(mo.tier_progress(t, {**m, "subscribers": {"value": 900, "rate": -1, "status": "ok"}})["required"][0]["eta"].startswith("Estimate: not growing"),
   "no growth -> no date")

# ---------- 2. rules check: regex, Claude, uncertain ----------
PAGE = {"html": "<html><body><h2>Eligibility</h2><p>Get 1,000 subscribers with 4,000 qualified watch hours in the last 12 months, or</p>"
                "<p>Get 1,000 subscribers with 10 million qualified Shorts views in the last 90 days.</p><script>x='1 subscribers with 2 watch hours'</script></body></html>"}


class Resp:
    def __init__(self, t): self.text = t
    def raise_for_status(self): pass


httpx.get = lambda url, **k: Resp(PAGE["html"])
ok(mo.extract_regex(mo._page_text(PAGE["html"])) == {"ypp": {"subscribers": 1000, "watch_hours_365d": 4000, "shorts_views_90d": 10_000_000}},
   "the regex reads YouTube's own sentences")
ok(mo.extract_regex("Get 1,000 subscribers with 4,000 qualified watch hours in the past 12 months. Get 1,000 subscribers with 10 million qualified Shorts views in the past 90 days")
   is not None, "'past' (the India page) is read too")
ok(mo.extract_regex("Get 1,000 subscribers with 4,000 qualified watch hours in the last 12 months") is None, "a path missing = not sure")
ok(mo.extract_regex("Get 1,000 subscribers with 4,000 watch hours in the last 12 months. Get 500 subscribers with 3,000 watch hours in the last 12 months. "
                    "Get 1,000 subscribers with 10 million Shorts views in the last 90 days") is None, "two different numbers for one path = not sure")

with tenant.use(tenant.OWNER):
    r = mo.check_rules(force=True)
ok(r["result"] == "same" and r["via"] == "regex" and not mo._history(), "same numbers: nothing stored, no history: " + str(r))
ok(mo.check_rules()["result"] == "not_due", "acts once a week")
PAGE["html"] = PAGE["html"].replace("1,000 subscribers", "2,000 subscribers")
sent.clear()
r = mo.check_rules(force=True)
ok(r["result"] == "updated" and mo.thresholds(mo.rules())["ypp"]["subscribers"] == 2000, "a real change updates the stored rules: " + str(r.get("changes")))
h = mo._history()
ok(len(h) == 1 and mo.thresholds(h[0]["rules"])["ypp"]["subscribers"] == 1000 and h[0]["at"], "the old version is kept with its date")
ok(mo.rules()["updated_at"] == utcnow().date().isoformat() and any("rules changed" in x[1] for x in sent), "dated, and the owner is told")
PAGE["html"] = "<p>Requirements are being updated.</p>"
sent.clear()
before = mo.rules()
r = mo.check_rules(force=True)
ok(r["result"] == "uncertain" and mo.rules() == before and any("please check" in x[1] for x in sent), "not readable for sure: nothing changes, owner asked to check")
httpx.get = lambda url, **k: (_ for _ in ()).throw(RuntimeError("offline"))
ok(mo.check_rules(force=True)["result"] == "uncertain" and mo.rules() == before, "page unreachable: nothing changes")
httpx.get = lambda url, **k: Resp(PAGE["html"])

# Claude (fake SDK): used when ANTHROPIC_API_KEY is set
CL = {"answer": None, "kw": None}


class FakeAnthropic:
    def __init__(self, *a, **k):
        self.messages = types.SimpleNamespace(create=self.create)

    def create(self, **k):
        CL["kw"] = k
        return types.SimpleNamespace(stop_reason="end_turn", content=[types.SimpleNamespace(type="text", text=json.dumps(CL["answer"]))])


sys.modules["anthropic"] = types.SimpleNamespace(Anthropic=FakeAnthropic)
os.environ["ANTHROPIC_API_KEY"] = "test-key"
PAGE["html"] = "<p>Get 1,000 subscribers with 4,000 qualified watch hours in the last 12 months, or Get 1,000 subscribers with 10 million qualified Shorts views in the last 90 days.</p>"
base = {"certain": True, "subscribers": 1000, "watch_hours_12_months": 4000, "shorts_views_90_days": 10_000_000, "lower_tier_present": False,
        "lower_subscribers": 0, "lower_public_uploads_90_days": 0, "lower_watch_hours_12_months": 0, "lower_shorts_views_90_days": 0}
CL["answer"] = {**base, "certain": False}
r = mo.check_rules(force=True)
ok(r["result"] == "uncertain" and mo.thresholds(mo.rules())["ypp"]["subscribers"] == 2000, "Claude unsure = no change, even though the regex could read it")
ok(CL["kw"]["model"] == "claude-opus-5-5" and CL["kw"]["output_config"]["format"]["type"] == "json_schema", "claude-opus-5-5 with structured output")
CL["answer"] = {**base, "subscribers": 1500}
ok(mo.check_rules(force=True)["result"] == "uncertain", "Claude and the regex disagree = no change")
CL["answer"] = {**base, "lower_tier_present": True, "lower_subscribers": 500, "lower_public_uploads_90_days": 3,
                "lower_watch_hours_12_months": 3000, "lower_shorts_views_90_days": 3_000_000}
r = mo.check_rules(force=True)
fan = [x for x in mo.rules()["tiers"] if x["key"] == "fan"][0]
ok(r["result"] == "updated" and r["via"] == "claude" and fan["active"] and mo.thresholds(mo.rules())["ypp"]["subscribers"] == 1000,
   "Claude reads both tiers: the main one back to 1,000, the lower tier switched on")
CL["answer"] = {**base, "subscribers": 1000, "shorts_views_90_days": 5}
ok(mo.check_rules(force=True)["result"] == "uncertain", "absurd numbers are not trusted")
os.environ.pop("ANTHROPIC_API_KEY")
mo.save_rules(json.loads(json.dumps(mo.SEED)), "test reset")
sent.clear()

# ---------- 3. the page, refresh, the one-time notification, earnings, permissions, tenants ----------
PW = "customer-pass-12345"
mk = lambda: TestClient(main.app, raise_server_exceptions=False)
with mk() as owner, mk() as c1, mk() as anon:
    owner.post("/api/login", json={"username": "admin", "password": "owner-test-pass-88"})
    now = utcnow()

    def channel(name, subs_then, subs_now, uploads):
        with SessionLocal() as s:
            dd = Destination(channel_id="UC-" + name, name=name, token="x"); s.add(dd); s.flush()
            s.add(ChannelStat(destination_id=dd.id, at=now - timedelta(days=30), subscribers=subs_then, views=0, videos=0))
            s.add(ChannelStat(destination_id=dd.id, at=now - timedelta(days=28), subscribers=subs_then + 20, views=0, videos=0))
            s.add(ChannelStat(destination_id=dd.id, at=now, subscribers=subs_now, views=0, videos=0))
            for i in range(uploads):
                s.add(VideoStat(video_id=f"{name[:3]}{i:08d}", destination_id=dd.id, title=f"{name} short {i}", privacy="public",
                                published_at=now - timedelta(days=i * 3)))
            s.add(VideoStat(video_id=f"{name[:3]}PRIVATE1", destination_id=dd.id, title="hidden", privacy="private", published_at=now))
            s.commit()
            return dd.id

    o1 = channel("Foodfallen", 600, 880, 40)
    g = owner.get("/api/monetization").json()
    c = g["channels"][0]
    tier = c["tiers"][0]
    sub = tier["required"][0]
    ok(len(c["tiers"]) == 1 and tier["key"] == "ypp", "only active tiers are measured (the lower tier is off until checked)")
    ok(sub["value"] == 880 and sub["pct"] == 88.0 and sub["eta_days"] == 13, f"subscribers from the synced stats, pace over ~28 days: {sub}")
    ok(all(x["status"] == "waiting" for p in tier["paths"] for x in p), "Analytics not read yet: 'waiting', no numbers made up")
    ok(g["is_super"] and "rules_json" in g and g["rules"]["updated_at"], "the Super Admin gets the rules JSON")

    r = owner.post("/api/monetization/refresh").json()
    tier = r["channels"][0]["tiers"][0]
    sh = tier["paths"][1][0]
    ok(r["refreshed"] and sh["value"] == 4_000_000 and sh["pct"] == 40.0, "Shorts views (90 days) from Analytics, by content type")
    ok(tier["paths"][0][0]["value"] == 1500 and "levels off" in tier["paths"][0][0]["eta"], "long-video watch hours = minutes / 60 (Shorts excluded)")
    ok(not tier["eligible"] and not sent, "not there yet: no notification")
    ok(owner.post("/api/monetization/refresh").json()["refreshed"] is False, "Update now is limited to once every 15 minutes")

    # reach it
    with SessionLocal() as s:
        s.add(ChannelStat(destination_id=o1, at=utcnow(), subscribers=1100, views=0, videos=0)); s.commit()
    AN["shorts90"] = 10_500_000
    set_setting("ypp-refresh-at", "")
    r = owner.post("/api/monetization/refresh").json()
    ch = r["channels"][0]
    ok(ch["eligible"] and ch["tiers"][0]["pct"] == 100, "1,100 subscribers + 10.5M Shorts views = eligible")
    ok(len(sent) == 1 and "does not start earning" in sent[0][1] and sent[0][0] == tenant.OWNER, "one notification, honest wording")
    for _ in range(2):
        set_setting("ypp-refresh-at", "")
        owner.post("/api/monetization/refresh")
    mo.daily_due()
    ok(len(sent) == 1, "sent only once, however often it is read again")

    ok(owner.post("/api/monetization/status", json={"dest_id": o1, "status": "applied"}).json()["channels"][0]["status"] == "applied", "manual status saved")
    ok(owner.post("/api/monetization/status", json={"dest_id": o1, "status": "paid"}).status_code == 400, "only the four statuses")
    ok(owner.post("/api/monetization/status", json={"dest_id": 999, "status": "applied"}).status_code == 404, "an unknown channel is refused")

    # earnings
    e = owner.get("/api/monetization").json()["channels"][0]["earnings"]
    ok(e == {"scope": False, "status": "no_scope"}, "without the earnings scope: the button, no numbers")
    loc = owner.get("/auth/earnings", follow_redirects=False)
    youtube.configured = lambda: True
    youtube.google_client = lambda: ("cid.apps.googleusercontent.com", "secret")
    loc = owner.get("/auth/earnings", follow_redirects=False)
    ok(loc.status_code == 302 and "yt-analytics-monetary.readonly" in loc.headers["location"] and "youtube.upload" in loc.headers["location"],
       "Connect earnings = the usual Google sign-in plus the earnings scope")
    ok("monetary" not in youtube.login_url(), "the usual Connect does not ask for earnings")
    SCOPES[(tenant.OWNER, o1)] = [youtube.ANALYTICS_SCOPE, youtube.MONETARY_SCOPE]
    today = utcnow().date()
    REV["days"] = [[(today - timedelta(days=2)).isoformat(), 41.5], [(today - timedelta(days=1)).isoformat(), 52.25]]
    REV["videos"] = [["Foo00000001", 30.0, 9000], ["Foo00000002", 0.0, 10]]
    set_setting("ypp-refresh-at", "")
    e = owner.post("/api/monetization/refresh").json()["channels"][0]["earnings"]
    month = round(sum(v for k, v in REV["days"] if k.startswith(today.strftime("%Y-%m"))), 2)
    ok(e["scope"] and e["yesterday"] == 52.25 and e["last_day"] == (today - timedelta(days=1)).isoformat() and e["last_day_revenue"] == 52.25
       and e["month"] == month and e["currency"] == "INR" and "today" not in e,
       f"yesterday / last day with data (YouTube is late) / this month: {e.get('yesterday')} {e.get('last_day')} {e.get('month')}")
    ok([v["video_id"] for v in e["videos"]] == ["Foo00000001"] and e["videos"][0]["title"] == "Foodfallen short 1", "per Short, with its title; zero rows left out")

    # a customer: own channels only, own notification, switch off = blocked
    anon.post("/api/register", json={"name": "Asha", "brand": "Asha Studio", "email": "asha@example.com", "password": PW, "accept_terms": True})
    aid = next(u["id"] for u in owner.get("/api/admin/users").json()["users"] if u["email"] == "asha@example.com")
    tid = owner.post(f"/api/admin/users/{aid}/approve").json()["tenant_id"]
    c1.post("/api/login", json={"username": "asha@example.com", "password": PW})
    with tenant.use(tid):
        set_setting("onboarding", '{"finished": true}')
        a1 = channel("Asha cooks", 10, 50, 5)
        NO_SCOPE.add((tid, a1))
    g = c1.get("/api/monetization").json()
    ok([x["name"] for x in g["channels"]] == ["Asha cooks"] and not g["is_super"] and "rules_json" not in g, "a customer sees only their own channel")
    ok(g["rules"]["updated_at"] and g["rules"]["tiers"][0]["key"] == "ypp", "…and the shared rules")
    c1.post("/api/monetization/refresh")
    g = c1.get("/api/monetization").json()
    ok(g["channels"][0]["tiers"][0]["paths"][0][0]["status"] == "reconnect", "their login without the Analytics scope: 'connect again'")
    ok(c1.post("/api/monetization/status", json={"dest_id": a1, "status": "rejected"}).status_code == 200, "customer sets their own status")
    with tenant.use(tenant.OWNER):
        ok(get_setting(f"ypp-status:{o1}") == "applied", "the owner's status is untouched by the customer (same channel number, other copy)")
    ok(owner.get("/api/monetization").json()["channels"][0]["name"] == "Foodfallen", "the owner never sees the customer's channel")
    ok(c1.post("/api/admin/monetization/rules", json={"rules": "{}"}).status_code == 403 and c1.post("/api/admin/monetization/check").status_code == 403,
       "rules can be changed by the Super Admin only")
    owner.post(f"/api/admin/users/{aid}/access", json={"perms": {"page.monetization": False}})
    ok(c1.get("/api/monetization").status_code == 403 and c1.post("/api/monetization/refresh").status_code == 403, "switch off: page addresses refused")
    loc = c1.get("/auth/earnings", follow_redirects=False)
    ok(loc.status_code == 302 and "connect_error" in loc.headers["location"], "switch off: Connect earnings refused")
    with tenant.use(tid):
        sent.clear()
        ok(acl.feature("page.monetization") is False, "background work sees the switch off (the daily job is skipped)")
    ok(owner.get("/api/monetization").status_code == 200, "the Super Admin is never blocked")
    me = c1.get("/api/me").json()
    ok(me["access"]["perms"]["page.monetization"] is False, "the dashboard hides the page from /api/me")
    owner.post(f"/api/admin/users/{aid}/access", json={"perms": {"page.monetization": True}})
    ok(c1.get("/api/monetization").status_code == 200, "switch on again: open")

    # Super Admin edits the rules by hand
    bad = owner.post("/api/admin/monetization/rules", json={"rules": '{"tiers": [{"key": "x", "name": "X", "required": [{"metric": "likes", "target": 5}]}]}'})
    ok(bad.status_code == 400 and "unknown metric" in bad.json()["detail"], "invalid rules refused with the reason")
    ok(owner.post("/api/admin/monetization/rules", json={"rules": "not json"}).status_code == 400, "not JSON refused")
    nr = json.loads(json.dumps(mo.SEED)); nr["tiers"][0]["required"][0]["target"] = 1200
    g = owner.post("/api/admin/monetization/rules", json={"rules": json.dumps(nr)}).json()
    ok(g["rules"]["tiers"][0]["required"][0]["target"] == 1200 and g["rules"]["history"][-1]["why"] == "edited by the Super Admin", "hand edit saved, old version kept")
    ok(c1.get("/api/monetization").json()["rules"]["tiers"][0]["required"][0]["target"] == 1200, "every account uses the one set of rules")

# ---------- 4. registrations ----------
ok(("page.monetization", "pages") in [(k, g) for k, g, _l, _d in acl.PERMS] and acl.DEFAULT["page.monetization"] is True and "monetization" in acl.PAGES,
   "page switch in acl.PERMS, on by default")
html = open(os.path.join(os.environ.get("RS_CODE", r"D:\integ-final"), "static", "index.html"), encoding="utf-8").read()
ok('data-p="monetization"' in html and "'monetization'" in html and 'id="p-monetization"' in html and "Reaching 100% does not start earning" in html,
   "the page is in the dashboard, with the honest wording")

# ---------- 5. found by the review before going live ----------
m3 = {"subscribers": {"value": 1000, "rate": 1, "status": "ok"}, "watch_hours_365d": {"value": 3999, "rate": 1, "status": "ok"},
      "shorts_views_90d": {"value": 9_999_000, "rate": 1, "status": "ok"}}
p3 = mo.tier_progress(t, m3)
ok(not p3["eligible"] and p3["pct"] < 100 and p3["paths"][0][0]["pct"] == 99.9, "3,999 of 4,000 hours is NOT reached (no rounding up to 100%)")
ok(mo.tier_progress(t, {**m3, "watch_hours_365d": {"value": 4000, "rate": 1, "status": "ok"}})["eligible"], "4,000 exactly is reached")
with tenant.use(tenant.OWNER):
    with SessionLocal() as s:
        dd = Destination(channel_id="UC-amp", name="Food & <Fun>", token="x"); s.add(dd); s.commit(); amp = dd.id
    sent.clear()
    mo.notify_reached(amp, "Food & <Fun>", [{**p2, "key": "ypp"}])
    ok(len(sent) == 1 and "Food &amp; &lt;Fun&gt;" in sent[0][1], "names are escaped for Telegram's HTML mode")
    set_setting(f"ypp-status:{amp}", "approved")
    sent.clear()
    mo.notify_reached(amp, "x", [{**p2, "key": "fan"}])
    ok(not sent, "a channel that already applied / is approved gets no 'reached' message")
    ok(mo._fail_status(RuntimeError("<HttpError 403 ... YouTube Analytics API has not been used in project 1 before or it is disabled>")) == "api_off"
       and mo._fail_status(RuntimeError("<HttpError 403 quotaExceeded>")) == "quota"
       and mo._fail_status(RuntimeError("<HttpError 403 Request had insufficient authentication scopes>")) == "reconnect"
       and mo._fail_status(youtube.NeedsReconnect()) == "reconnect", "API off / quota / missing scope are told apart (not all 'reconnect')")
    set_setting(f"ypp-an:{amp}", json.dumps({"fetched_at": "2026-12-01T00:00:00Z", "shorts_views_90d": 5000, "shorts_views_28d": 100,
                                              "watch_hours_365d": 10, "watch_hours_28d": 1}))
    set_setting(f"ypp-an-status:{amp}", "error: boom")
    mm = mo.measure(amp)
    ok(mm["shorts_views_90d"]["value"] == 5000 and "2026-12-01" in mm["shorts_views_90d"]["note"], "a failed read keeps the last numbers, with a note")
    set_setting(f"ypp-earn:{amp}", "{broken")
    SCOPES[(tenant.OWNER, amp)] = [youtube.MONETARY_SCOPE]
    ok(mo.earnings_view(amp)["scope"] is True, "broken stored earnings do not break the page")
ok("(t.required||[])" in html and "yppEarn',String(Date.now())" in html, "the rules list survives a tier without 'required'; the earnings flag expires")
