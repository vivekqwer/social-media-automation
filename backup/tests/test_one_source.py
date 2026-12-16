"""One Short per source video (14 Dec 2026) + titles that never end on a cut search phrase."""
import os, sys, tempfile
from datetime import timedelta
from types import SimpleNamespace as N
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"; os.environ["KEYWORDS_OFFLINE"] = "1"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\merge-nov30"))
from app import main, onesource, hooks, autopilot, backup, tenant, db  # noqa: E402,F401
from app.db import SessionLocal, Clip, Project, Destination, Channel, set_setting, get_setting, utcnow  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)
now = utcnow()

# ---------------------------------------------------------------- the switch
ok(not onesource.on(), "off until switched on")
ok(onesource.migrate() == "1" and onesource.on(), "start-up: the owner's copy starts ON")
set_setting(onesource.KEY, "0"); onesource.migrate()
ok(not onesource.on(), "a later choice is never changed")
set_setting(onesource.KEY, "1")
ok("one_per_source" in backup.PROTECTED, "kept on restore")

with SessionLocal() as s:
    dest = Destination(name="Foody"); dest2 = Destination(name="Other"); s.add_all([dest, dest2]); s.flush()
    ch = Channel(kind="channel", query="q", mode="cc", destination_id=dest.id, auto=True, clips_per_video=3); s.add(ch); s.flush()
    pa = Project(url="u", video_id="AAA", title="Dhokla", channel="c", mode="cc", channel_ref=ch.id)
    pa2 = Project(url="u", video_id="AAA", title="Dhokla again", channel="c", mode="cc", channel_ref=ch.id)  # 2nd source, same video
    pb = Project(url="u", video_id="BBB", title="Pav Bhaji", channel="c", mode="cc", channel_ref=ch.id)
    pc = Project(url="u", video_id="CCC", title="Bhel", channel="c", mode="cc", channel_ref=ch.id)
    po = Project(url="u", video_id="OWN", title="My vlog", channel="me", mode="original")
    s.add_all([pa, pa2, pb, pc, po]); s.flush()
    t = lambda h: now + timedelta(hours=h)  # noqa: E731
    mk = lambda p, st, h, did=dest.id, **k: Clip(project_id=p.id, start=k.pop("start", 0), end=20, status=st, destination_id=did,  # noqa: E731
                                                 publish_at=t(h) if h is not None else None, title="x", **k)
    a1, a2, a3 = mk(pa, "queued", 30, start=0), mk(pa, "queued", 10, start=40), mk(pa2, "rendered", 50, start=80)
    b_up, b1 = mk(pb, "uploaded", -5, youtube_id="yb"), mk(pb, "queued", 20, start=40)
    c1 = mk(pc, "queued", 40)
    c_other = mk(pc, "queued", 45, did=dest2.id, start=40)  # same video, another channel: not a repeat there
    o1, o2 = mk(po, "queued", 60), mk(po, "queued", 70, start=40)  # my own videos: never touched
    fl = mk(pa, "queued", 80, start=120, kw={"long": True})  # a long compilation: never touched
    s.add_all([a1, a2, a3, b_up, b1, c1, c_other, o1, o2, fl]); s.commit()
    ids = {k: v.id for k, v in dict(a1=a1, a2=a2, a3=a3, b1=b1, c1=c1, c_other=c_other, o1=o1, o2=o2, fl=fl).items()}

r = onesource.sweep(dry=True)
ok(sorted(r["ids"]) == sorted([ids["a1"], ids["a3"], ids["b1"]]), f"dry run names the extra ones only ({r['ids']})")
with SessionLocal() as s:
    ok(s.get(Clip, ids["a1"]).status == "queued", "a dry run changes nothing")
r = onesource.sweep()
with SessionLocal() as s:
    g = lambda k: s.get(Clip, ids[k])  # noqa: E731
    ok(g("a2").status == "queued", "the one that goes up first keeps its place")
    ok(g("a1").status == "draft" and g("a1").error.startswith(onesource.NOTE) and g("a1").publish_at is None
       and "#%d" % ids["a2"] in g("a1").error, "the later one of the same video is parked (note says which clip goes first)")
    ok(g("a3").status == "draft", "a clip of the same YouTube video from another source is parked too")
    ok(g("b1").status == "draft" and "already on the channel" in g("b1").error, "a video already on the channel: its waiting clip parked")
    ok(g("c1").status == "queued" and g("c_other").status == "queued", "one per channel: the same video on another channel is fine")
    ok(g("o1").status == "queued" and g("o2").status == "queued", "my own videos are never touched")
    ok(g("fl").status == "queued", "long compilations are never touched")
    ok(not g("a1").error.startswith("Parked:"), "never put back by the daily un-park job (its notes start 'Parked:')")
ok(onesource.sweep()["parked"] == 0, "a second run changes nothing")

# the upload gate
with SessionLocal() as s:
    s.get(Clip, ids["a2"]).status = "uploaded"
    late = Clip(project_id=pa.id, start=200, end=220, status="queued", destination_id=dest.id, publish_at=t(1), title="x")
    s.add(late); s.commit()
    p = s.get(Project, late.project_id)
    ok(not onesource.upload_ok(s, late, p) and late.status == "draft", "upload gate: video already on the channel -> parked")
    lone = s.get(Clip, ids["c1"])
    ok(onesource.upload_ok(s, lone, s.get(Project, lone.project_id)), "upload gate: a new video goes up")
    # the owner brings a parked clip back by hand: never parked again
    back = s.get(Clip, ids["b1"]); back.status, back.error, back.publish_at = "queued", None, t(5); s.commit()
    ok(onesource.upload_ok(s, back, s.get(Project, back.project_id)) and back.status == "queued",
       "a parked clip the owner put back by hand is never parked again")
ok(ids["b1"] not in onesource.sweep()["ids"], "... not by the timed job either")
set_setting(onesource.KEY, "0")
with SessionLocal() as s:
    x = Clip(project_id=pb.id, start=300, end=320, status="queued", destination_id=dest.id, publish_at=t(2), title="x"); s.add(x); s.commit()
    ok(onesource.upload_ok(s, x, s.get(Project, x.project_id)) and onesource.sweep()["parked"] == 0, "switch off: nothing is parked")
set_setting(onesource.KEY, "1")

# new clips: one per video, none when another source already made one
import inspect  # noqa: E402
src = inspect.getsource(autopilot._make_clips)
ok("onesource.made_already" in src and "n = 1" in src and "fresh[:n]" in src, "sources make one clip per video while it is on")
with SessionLocal() as s:
    newp = Project(url="u", video_id="AAA", title="Dhokla third", channel="c", mode="cc", channel_ref=ch.id); s.add(newp); s.commit()
    ok(onesource.made_already(s, newp, dest.id), "another source already has a Short of this video for the channel")
    ok(not onesource.made_already(s, newp, dest2.id), "... not for another channel")
from app import scheduler  # noqa: E402
ok("onesource.upload_ok" in inspect.getsource(scheduler._process_queue), "the upload round has the gate")
ok("one_source_sweep" in inspect.getsource(scheduler.start), "the timed job is registered")

# ---------------------------------------------------------------- titles
P = lambda title: N(title=title, channel="", video_id="v", id=1)  # noqa: E731
cases = [("Rakesh Ji Ke Famous Rajma Chawal", "rakesh ji ke", "Rajma Chawal", "noun"),
         ("Making Indian Most Clean Bread in Bulk", "making indian", None, "sentence"),
         ("Expert Warns About Street Food Hygiene", "expert warns", None, "sentence"),
         ("Uncle Ji Ka Famous Dosa", "uncle ji ka", "Dosa", "noun"),
         ("Lady Selling Bakhri | Dirty Indian Street", None, None, "sentence"),
         ("Mumbai Famous Helicopter Bhel", "helicopter bhel", "Helicopter Bhel", "noun"),
         ("Pindi Chole Bhature at Rajan Ji, Delhi", None, "Pindi Chole Bhature at Rajan Ji", "noun"),
         ("Chocolate Pudding Recipe", "chocolate pudding", "Chocolate Pudding", "noun")]
for title, lead, want, kind in cases:
    got = hooks.topic_phrase(P(title), lead)
    ok(got[1] == kind and (want is None or got[0] == want), f"topic of {title!r}: {got}")
bad_end = set("ka ke ki se wala most indian old".split())
for title, lead, _w, _k in cases:
    with SessionLocal() as s:
        c = Clip(project_id=pa.id, start=0, end=20, destination_id=dest.id); s.add(c); s.commit()
        h = hooks._hook_core(P(title), c, "en", lead)
    words = [w.lower().strip("?!.…—:") for w in h.split() if w.isascii() and any(ch.isalpha() for ch in w)]
    ok("Best Making" not in h and "Ji Ke Ever" not in h and "Warns Ever" not in h, f"no broken title: {h!r}")
ok(hooks._shorten("Rakesh Ji Ke Famous Rajma Chawal Wala", 14).split()[-1].lower() not in bad_end, "a shortened topic never ends on 'ke'")

# [review] dish names with ka / ki stay whole; removed siblings do not count; un-park skips extra Shorts
for title, want in [("Gajar Ka Halwa Making", "Gajar Ka Halwa"), ("Aloo Ki Tikki", "Aloo Ki Tikki"), ("Rava Ki Idli Recipe", "Rava Ki Idli")]:
    ok(want in hooks.topic_phrase(P(title), None)[0], f"[review] dish name kept whole: {title!r} -> {hooks.topic_phrase(P(title), None)}")
ok(hooks.topic_phrase(P("Pani Puri"), None, "pani puri wala")[0] == "Pani Puri", "[review] the owner's hint keeps its words (only a dangling end goes)")
with SessionLocal() as s:
    gone = Clip(project_id=pc.id, start=500, end=520, status="uploaded", destination_id=dest.id, youtube_id="yc", yt_state="removed", title="x")
    s.add(gone); s.commit()
    w = s.get(Clip, ids["c1"])
    ok(onesource.upload_ok(s, w, s.get(Project, w.project_id)) and w.status == "queued", "[review] a removed sibling does not count as on the channel")
    pk = Clip(project_id=pb.id, start=600, end=620, status="draft", destination_id=dest.id, error="Parked: too many clips", title="x")
    s.add(pk); s.commit()
    ok(onesource.shown_elsewhere(s, pk), "[review] un-park: an extra Short of a video already on the channel is skipped")
ok("onesource.shown_elsewhere" in inspect.getsource(autopilot.unpark_due), "[review] the un-park job asks the rule")

# ---------------------------------------------------------------- videos from the PC folder that were cut from a source (16 Dec 2026)
from app import niche_guard, pcfolder  # noqa: E402
from app.db import PcItem, Worker  # noqa: E402
with SessionLocal() as s:
    s.query(Clip).filter(Clip.status.in_(("queued", "rendered"))).update({"status": "draft"}); s.commit()
    w = Worker(name="pc", token_hash="x") if hasattr(Worker, "token_hash") else Worker(name="pc")
    s.add(w); s.flush()
    def item(n, title, vid, mode, hrs, share=None):
        row = PcItem(sha=("%064x" % n), state="approved", tries=0, moves=0, created_at=now, worker_id=w.id, name="video.mp4", folder=f"f{n}",
                     size=1000, duration=20.0, width=720, height=1280, info={"title": title, "source": "https://youtu.be/" + vid, "licence": "CC BY"})
        p = share or Project(url="u", video_id=vid, title=title, tags=["a", "b", "c"], channel="c", channel_url="https://x/" + vid, mode=mode)
        s.add_all([row, p]); s.flush()
        c = Clip(project_id=p.id, start=0, end=20, status="queued", destination_id=dest.id, publish_at=now + timedelta(hours=hrs), title=title,
                 pc_item_id=row.id, meta_edited=True)
        s.add(c); s.flush(); row.clip_id = c.id
        return row, p, c
    r1, p1, k1 = item(1, "Masala Dosa street food", "PCVID000001", "cc", 30)
    r2, _, k2 = item(2, "Masala Dosa street food", "PCVID000001", "cc", 50, p1)
    r3, _, k3 = item(3, "Vietnam Visa for Indians", "PCVID000003", "cc", 60)
    r4, _, k4 = item(4, "My Vietnam trip", "", "original", 70)
    for i in range(5):
        item(10 + i, f"Paneer curry recipe {i}", f"PCVID00010{i}", "cc", 80 + i)
    s.commit(); P_ = dict(k1=k1.id, k2=k2.id, k3=k3.id, k4=k4.id, r2=r2.id, r3=r3.id)
    f = pcfolder.video_path(k2); f.parent.mkdir(parents=True, exist_ok=True); f.write_bytes(b"v"); k2.output_path = str(f); s.commit()
got = onesource.sweep()
ok(any(x["id"] == P_["r2"] for x in pcfolder.listing(SessionLocal())["recent"]), "[review] a set-aside PC video is always in the list")
with SessionLocal() as s:
    ok(got["ids"] == [P_["k2"]] and s.get(Clip, P_["k1"]).status == "queued", f"[pc] the second Short of one source from the PC folder is parked ({got['ids']})")
    row = s.get(PcItem, P_["r2"])
    ok(row.state == "skipped" and "one Short per source" in row.note and not f.exists(), "[pc] ... shown as skipped, the server's copy is gone (the PC keeps its file)")
    ok("From my PC" in s.get(Clip, P_["k2"]).error, "[pc] ... the note says where to bring it back")
niche_guard.set_enabled(True) if hasattr(niche_guard, "set_enabled") else None
real = niche_guard.profile
niche_guard.profile = lambda s_, did: {"label": "food", "stems": niche_guard._video_stems("dosa paneer curry recipe street food masala", []), "typical": set(), "indian": False} if did == 1 else None
blk = niche_guard.blocked_hit; niche_guard.blocked_hit = lambda *a: ""
got = niche_guard.apply()
with SessionLocal() as s:
    k3 = s.get(Clip, P_["k3"])
    ok(got["parked"] == 1 and k3.status == "draft" and k3.error.startswith("Parked: off topic"), f"[pc] an off-topic source video from the PC folder is parked ({got})")
    ok("From my PC" in k3.error and s.get(PcItem, P_["r3"]).state == "skipped", "[pc] ... skipped in the list, with the way back")
    ok(s.get(Clip, P_["k4"]).status == "queued", "[pc] my own recording is never touched")
    row = s.get(PcItem, P_["r3"])
    ok(pcfolder.unskip(s, row) == "", "[pc] Back in the list")
    pcfolder.main_destination = lambda s_: s_.get(Destination, 1)
    c, why = pcfolder.approve(s, s.get(PcItem, P_["r3"]))
    ok(c is not None and c.id == P_["k3"] and c.status == "queued" and c.pc_item_id == P_["r3"], f"[pc] approve: the same clip again, no duplicate ({why})")
ok(niche_guard.apply()["parked"] == 0, "[pc] brought back by the owner: never parked again")
niche_guard.profile, niche_guard.blocked_hit = real, blk
with SessionLocal() as s:
    s.get(PcItem, P_["r3"]).state = "new"; s.commit()
    c, why = pcfolder.approve(s, s.get(PcItem, P_["r3"]))
    ok(c is None and "twice" in why, f"[review] a PC video that waits already is never approved a second time ({why})")
from app import metadata  # noqa: E402
ok(metadata._keep_marks({"lead": "x"}, {"niche_parked": "t", "one_src_parked": True, "lead": "old"}) == {"lead": "x", "niche_parked": "t", "one_src_parked": True},
   "[review] new keywords keep the marks")
with SessionLocal() as s:
    pk = s.get(Clip, P_["k2"]); pk.error = "Parked: off topic for Foody"; s.commit()
autopilot.unpark_due(force=50)
ok(SessionLocal().get(Clip, P_["k2"]).status == "draft", "[review] the daily un-park never takes a PC video")
