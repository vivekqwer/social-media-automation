"""Creator discovery may search once a day even when uploads load the day's YouTube units (it got 0 searches for a
week), but never at the cost of an upload that still fits."""
import os, sys, tempfile
d = tempfile.mkdtemp(); os.environ["DATA_DIR"] = d; os.environ["DATABASE_URL"] = "sqlite:///" + d.replace("\\", "/") + "/t.db"
os.environ["APP_PASSWORD"] = "owner-test-pass-88"
sys.path.insert(0, os.environ.get("RS_CODE", r"D:\fix-safe"))
from app import main, quota, creator_discovery as cd  # noqa: E402,F401
from app import db  # noqa: E402
from app.db import set_setting  # noqa: E402
db.Base.metadata.create_all(db.engine)
ok = lambda c, m: print(("PASS " if c else "FAIL ") + m, flush=True)
day, sday = "quota:" + quota._pt_day(), "quota-search:" + quota._pt_day()


def block(used, searched=0):
    set_setting(day, str(used)); set_setting(sday, str(searched))
    return cd.search_block()


ok(not block(0), "start of the day: a search is allowed")
ok(not block(8250), "after 5 uploads (1750 units left, no upload fits any more): allowed")
ok(not block(8000), "an upload still fits after the search: allowed")
ok(block(8100) != "", "the search would take the room of one more upload: refused")
ok(block(9900) != "", "almost nothing left: refused")
ok(block(8250, 400) == "" , "topic searches used 400: discovery's own search still allowed")
ok(block(8250, 500) != "", "500 units of searches used: refused")
ok(cd.SEARCHES_DAILY == 2, "two searches a day (the second when the first found nobody with an e-mail)")

# a lookup that could not be made must not drop the picks as "no e-mail" (nor close the day)
from app import permissions  # noqa: E402
set_setting(day, "0"); set_setting(sday, "0")


def failing(ids, force=False, status=None):
    if status is not None:
        status["failed"] = True
    return {}


permissions.lookup_emails = failing
n = {"label": "food", "key": "food", "dest_id": 1, "about": "food"}
picks = [{"channel_id": "UCa", "channel": "A", "video_id": "v", "title": "t", "views": 100}]
st = {}
ok(cd._add(n, picks, "daily", 5, need_email=True, status=st) == [] and st.get("failed"), "lookup failed: nobody added, failure reported")
permissions.lookup_emails = lambda ids, force=False, status=None: {}  # looked, nobody shows an address
ok(cd._add(n, picks, "daily", 5, need_email=True, status={}) == [], "looked, no e-mail: not added")
# 3550 units left: two uploads fit; after a 101-unit search only one would: refused
ok(block(6450) != "", "the search would cost one of two uploads that fit: refused")
