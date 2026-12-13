import os
from datetime import datetime, timezone

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, Float, ForeignKey, Integer, String, Text, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

from . import tenant
from .config import BASE_DATA_DIR, DATABASE_URL


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


IS_SQLITE = DATABASE_URL.startswith("sqlite")
connect_args = {"check_same_thread": False} if IS_SQLITE else {}


def pool_options(url: str) -> dict:
    """Connection pool of the database. PostgreSQL (Railway): ONE engine — and so one pool — serves every customer (each
    customer is a schema of the same database), so the pool is sized for the whole server: 10 kept + 20 extra = at most
    30 connections, well inside Railway Postgres' 100. A request that cannot get one within 10 s fails fast instead of
    holding a thread for 30 s (SQLAlchemy's default 5 + 10 was used up by a burst of dashboard reads on 24 Nov).
    SQLite keeps SQLAlchemy's own defaults (one file per customer, local use and tests)."""
    if url.startswith("sqlite"):
        return {"pool_pre_ping": True}
    num = lambda k, d: int(os.getenv(k) or d)  # noqa: E731
    return {"pool_pre_ping": True, "pool_size": num("DB_POOL_SIZE", 10), "max_overflow": num("DB_MAX_OVERFLOW", 20),
            "pool_timeout": num("DB_POOL_TIMEOUT", 10), "pool_recycle": 1800}


engine = create_engine(DATABASE_URL, connect_args=connect_args, **pool_options(DATABASE_URL))  # tenant 1 + the shared tables
Base = declarative_base()  # the tables every customer has a private copy of
_engines: dict[int, object] = {tenant.OWNER: engine}
_makers: dict[int, object] = {}
_ready: set[int] = set()
_ensure_lock = __import__("threading").Lock()


def engine_for(tenant_id: int | None = None):
    """The database of one customer. PostgreSQL: the same server, the customer's own schema. SQLite: own file."""
    tid = tenant.current() if tenant_id is None else int(tenant_id)
    eng = _engines.get(tid)
    if eng is None:
        if IS_SQLITE:
            path = tenant.root(tid) / "app.db"
            eng = create_engine(f"sqlite:///{path.as_posix()}", connect_args=connect_args, pool_pre_ping=True)
        else:  # every table name without a schema is looked up in this customer's schema
            eng = engine.execution_options(schema_translate_map={None: tenant.schema(tid)})
        _engines[tid] = eng
    return eng


def tenant_exists(tenant_id: int) -> bool:
    """Is there a private copy for this customer at all? (Never creates one.)"""
    tid = int(tenant_id)
    if tid == tenant.OWNER or tid in _ready:
        return True
    if IS_SQLITE:
        return (tenant.root(tid) / "app.db").exists() if (tenant._base_dir / "tenants" / str(tid)).exists() else False
    from sqlalchemy import text

    with engine.connect() as conn:
        return conn.execute(text("SELECT 1 FROM information_schema.schemata WHERE schema_name = :s"),
                            {"s": tenant.schema(tid)}).first() is not None


def ensure_tenant(tenant_id: int):
    """Create (or bring up to date) a customer's private tables. Safe to call again and again."""
    tid = int(tenant_id)
    if tid in _ready:
        return
    with _ensure_lock:
        if tid in _ready:
            return
        if tid != tenant.OWNER and not IS_SQLITE:
            from sqlalchemy import text

            with engine.begin() as conn:
                conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{tenant.schema(tid)}"'))
        Base.metadata.create_all(engine_for(tid))
        migrate(tid)
        _ready.add(tid)


class _Sessions:
    """`SessionLocal()` — a database session for whichever customer the running code is working for."""

    def __call__(self, **kw):
        tid = tenant.current()
        mk = _makers.get(tid)
        if mk is None:
            if tid != tenant.OWNER:
                ensure_tenant(tid)
            mk = _makers[tid] = sessionmaker(bind=engine_for(tid), expire_on_commit=False)
        return mk(**kw)


SessionLocal = _Sessions()


class Project(Base):
    __tablename__ = "projects"
    id = Column(Integer, primary_key=True)
    url = Column(String(500))
    video_id = Column(String(32), index=True)
    title = Column(String(500))
    channel = Column(String(300))
    channel_url = Column(String(500))
    license = Column(String(200))
    description = Column(Text)
    tags = Column(JSON, default=list)
    duration = Column(Integer, default=0)
    heatmap = Column(JSON, default=list)
    moments = Column(JSON, default=list)
    mode = Column(String(20))  # cc | permission | commentary | original (my own ReelGen reel)
    permission_note = Column(Text)
    channel_ref = Column(Integer, index=True)  # set when created by autopilot
    quick = Column(JSON)  # Quick upload settings + progress {format, length, publish_at, captions, state, step, clip_id}
    caption_track = Column(JSON)  # whole json3 caption track (from the helper PC), sliced per clip
    analysis_pending = Column(Boolean, default=False)  # waiting for the helper PC to read replays/comments
    analysis_since = Column(DateTime)
    analysis_lease = Column(DateTime)
    analysis_tries = Column(Integer, default=0)
    src_views = Column(BigInteger)  # views of the source video when it was read (the popularity floor: app/plan.py);
    #                                 BIGINT: a hit video has more views than a 32-bit number holds
    src_published = Column(String(40))  # when the source video went up (ISO time, or yt-dlp's YYYYMMDD)
    created_at = Column(DateTime, default=utcnow)


class Clip(Base):
    __tablename__ = "clips"
    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id"), index=True)
    start = Column(Float)
    end = Column(Float)
    aspect = Column(String(8), default="16:9")
    overlays = Column(JSON, default=list)
    effects = Column(JSON, default=list)
    voice_text = Column(Text)
    voice_path = Column(String(500))
    voice_offset = Column(Float, default=0.0)
    orig_volume = Column(Float, default=1.0)
    title = Column(String(200))
    description = Column(Text)
    tags = Column(JSON, default=list)
    kw = Column(JSON)  # keyword helper: what was chosen, from where and when {at, lead, net, note, items: [{k, src, hot, used}]}
    meta_edited = Column(Boolean)  # the owner changed title/description/tags by hand: the keyword helper leaves them alone
    publish_at = Column(DateTime)  # UTC, naive
    destination_id = Column(Integer)
    attempted_at = Column(DateTime)  # last upload attempt (quota accounting)
    autoqueue = Column(Boolean, default=False)  # re-queue automatically after a re-render
    captions = Column(JSON, default=list)  # [{s, e, t}] relative to clip start
    caption_style = Column(JSON)  # {on, lang, pos, size, color}
    tts_pending = Column(Text)  # JSON {text, voice} waiting for the helper PC
    thumb_text = Column(String(120))  # big text on the auto thumbnail (empty = from title)
    thumb_path = Column(String(500))
    thumb_custom = Column(Boolean, default=False)  # user uploaded their own image
    thumb_note = Column(Text)  # result of setting the thumbnail on YouTube
    thumb_pending = Column(Boolean, default=False)  # YouTube refused it; retried automatically until it works
    short_cover = Column(Boolean, default=True)  # Shorts: show the thumbnail in the first moment of the video
    reframe = Column(Boolean, default=True)  # Shorts: crop follows the person instead of the centre
    fit = Column(String(8))  # Shorts/square from a wide video: full (whole picture, blurred background; default) | wide | fill
    voice_fit = Column(String(8))  # speed = the voice-over is sped up/slowed down to end exactly with the clip
    frame_title = Column(Boolean)  # Shorts: title + small face at the top of every frame (None/True = on)
    cta_on = Column(Boolean)  # small "like and subscribe" reminder near the end of the video (None/True = on)
    sub_anim_on = Column(Boolean)  # animated like + subscribe + bell at the top (None/True = on; app/subscribe_anim.py)
    sub_anim_v = Column(Integer)  # what the finished video carries: None = made before it existed, 0 = without, -1 = failed, n = version
    hook_on = Column(Boolean)  # Shorts: open with the clip's best moment + big words (None/True = on; app/hookopen.py)
    hook_v = Column(Integer)  # what the finished video carries: None = made before it existed, 0 = without, -1 = failed, n = version
    hook_len = Column(Float)  # seconds of that opening in front of the clip in the finished video (0 = none)
    cut_v = Column(Integer)  # Shorts start/end on a hard cut (render.CUT_VERSION): None = made before, 0 = not a Short, -1 = re-make failed
    reuploaded_as = Column(Integer)  # this video was deleted from YouTube and uploaded again as that clip
    removed_at = Column(DateTime)  # deleted from YouTube and removed from the dashboard by the owner (kept as history)
    live_noted = Column(Boolean)  # the owner was told this video went live
    comment_on = Column(Boolean)  # first comment under the video (None = as the account setting says; False = not for this clip)
    comment_text = Column(Text)  # this clip's own comment words (empty = the account's words)
    comment_id = Column(String(64))  # the comment on YouTube, once posted (never posted twice)
    comment_state = Column(String(300))  # off | waiting[: why] | posting | posted | no permission | failed: why
    comment_tries = Column(Integer)  # failed attempts that may go away by themselves (network, YouTube busy)
    comment_next = Column(DateTime)  # not before this time (UTC): the publish time, or the next try
    meta_done = Column(Boolean, default=False)  # also posted to Instagram / Facebook
    meta_result = Column(JSON)
    thumb_variant = Column(Integer, default=0)  # 1 = second thumbnail tried automatically because views were low
    # thumbnail A/B (app/growth.py): {"state": "a"|"b"|"done", "a_at", "a_views", "b_at", "b_views", "end_views",
    #  "a_rate", "b_rate", "by": "ctr"|"views", "winner": "A"|"B", "note"}
    thumb_test = Column(JSON)
    thumb_style = Column(String(12))  # who made the automatic thumbnail: "d1" / "d1:<layout>" designer, "classic", "xd1" failed
    fetch_since = Column(DateTime)  # waiting for the helper PC since
    fetch_tries = Column(Integer, default=0)  # times a helper took the download job
    job_lease = Column(DateTime)  # a helper took this clip's job at; others wait until it expires
    credit_on = Column(Boolean, default=True)  # small 'Credit: channel' text on the video
    music = Column(String(40))  # background track key in the finished video (app/music.py); None = its own sound
    thumb_face = Column(Boolean, default=True)  # put my face (channel's or default) on the thumbnail
    band_face = Column(Boolean)  # the finished Short's title band carries the face photo (None = made before this was noted)
    yt_state = Column(String(60))  # last state seen on YouTube: ok | removed | rejected:<reason> | blocked:<n> ...
    yt_checked_at = Column(DateTime)
    # a copy of the finished video on the owner's PC (app/archive.py); the server's file goes once it is confirmed
    archived_at = Column(DateTime)  # the helper PC confirmed its copy (sha256 matched)
    archived_sha = Column(String(64))  # sha256 of out.mp4 as saved on the PC
    archived_src_sha = Column(String(64))  # sha256 of my own uploaded file (src/upload.mp4) as saved on the PC
    archive_lease = Column(DateTime)  # a helper took this clip's archive/restore job at
    restore_wanted = Column(DateTime)  # "Get the video back from the PC" was pressed at
    archive_note = Column(String(300))  # what last happened to the PC copy, in plain words
    archived_by = Column(Integer)  # the helper (workers.id) that holds the PC copy; "Get back" asks that one
    archived_size = Column(Integer)  # bytes of out.mp4 as saved (a file sent back may be at most 10% larger)
    archived_src_size = Column(Integer)  # bytes of src/upload.mp4 as saved
    archive_missing = Column(DateTime)  # the helper's daily folder list did not have this clip's file (nothing deleted)
    held_was = Column(String(20))  # status before the strike responder held this clip (status "held": it will not upload)
    kept_private = Column(Boolean)  # already on YouTube with a future publish time: set to private after a strike (strikes.py)
    pc_item_id = Column(Integer, index=True)  # made from a video in the folder on the owner's PC (app/pcfolder.py): the file
    #                                           comes from the helper shortly before its upload and is deleted after it
    # draft | rendering | rendered | queued | uploading | uploaded | failed | held (after a strike from its creator)
    status = Column(String(20), default="draft")
    output_path = Column(String(500))
    youtube_id = Column(String(32))
    error = Column(Text)
    quality = Column(JSON)  # quality check (app/quality.py): {v, score, reasons, kind, sig, at, signals, override, was}
    created_at = Column(DateTime, default=utcnow)


class Channel(Base):
    """Autopilot source: give a channel name/URL, the system pulls + clips + schedules by itself."""

    __tablename__ = "channels"
    id = Column(Integer, primary_key=True)
    kind = Column(String(10), default="channel")  # channel | topic (CC search) | reel (ReelGen) | trending (CC on trending topics)
    interval_hours = Column(Integer)  # how often this source runs (empty = AUTOPILOT_INTERVAL_HOURS)
    scripts = Column(JSON, default=list)  # reel sources: [{"text": ..., "used": bool}]
    voice = Column(String(60))  # reel sources: edge-tts voice (empty = from the script's language)
    query = Column(String(300))  # name, @handle or URL as typed by user; keywords for a topic
    resolved_url = Column(String(500))
    name = Column(String(300))
    mode = Column(String(20))  # cc | permission  (commentary needs manual edit -> drafts only)
    permission_note = Column(Text)
    auto = Column(Boolean, default=True)
    videos_per_run = Column(Integer, default=3)
    clips_per_video = Column(Integer, default=2)
    clip_len = Column(Integer, default=20)  # seconds; 20 since Nov 2026 (shorter Shorts are watched to the end more often)
    aspect = Column(String(8), default="9:16")
    gap_hours = Column(Integer, default=12)  # spacing between scheduled uploads
    destination_id = Column(Integer)  # which of my channels receives the uploads
    captions = Column(Boolean, default=False)  # add YouTube captions to every clip
    post_times = Column(String(100))  # daily upload times, e.g. '10:00,18:30' (user's local time)
    tz_offset = Column(Integer, default=0)  # minutes, JS getTimezoneOffset(): utc = local + offset
    review_first = Column(Boolean, default=False)  # True: clips wait for my approval instead of auto-queueing
    seen = Column(JSON, default=list)
    seen_topics = Column(JSON, default=list)  # trending sources: topics already used
    niche = Column(String(40))  # made by "What is your channel about?" (app/niches.py key, or custom:<topic>)
    pick = Column(String(12))  # channel sources: None / "newest" = newest first | "popular" = most viewed first (creator_discovery)
    auto_scripts = Column(Boolean, default=False)  # reel source: the helper's local AI writes scripts on trending topics
    script_wanted = Column(JSON)  # {"topic":..., "since":...} waiting for the helper's local AI
    last_run = Column(DateTime)
    last_status = Column(Text)
    created_at = Column(DateTime, default=utcnow)


class Destination(Base):
    """One of the user's own YouTube channels (OAuth-connected upload target)."""

    __tablename__ = "destinations"
    id = Column(Integer, primary_key=True)
    channel_id = Column(String(64), unique=True)
    name = Column(String(300))
    token = Column(Text)
    paused = Column(Boolean, default=False)  # uploads held (set automatically when YouTube removes/blocks a video)
    paused_reason = Column(Text)
    paused_at = Column(DateTime)
    title_lang = Column(String(10))  # titles, description hook and hashtags: None/"en" English | "hinglish" | "hi" (app/metadata.py)
    created_at = Column(DateTime, default=utcnow)


class Worker(Base):
    """A helper PC that downloads video sections / makes voice-overs where YouTube doesn't block."""

    __tablename__ = "workers"
    id = Column(Integer, primary_key=True)
    name = Column(String(120))
    token_hash = Column(String(64), unique=True)
    approved = Column(Boolean, default=False)
    pair_hash = Column(String(64))  # hash of the pairing code the helper shows; needed to approve it
    llm = Column(Boolean, default=False)  # a local AI (Ollama) is running on this helper PC
    ai_status = Column(String(200))  # what the helper is doing to set the local AI up (shown on the dashboard)
    archive_dir = Column(String(300))  # where this helper keeps the saved videos (it tells the server on every poll)
    inventory_at = Column(DateTime)  # this helper was last asked to list its archive folder
    central = Column(Boolean, default=False)  # the Super Admin's helper that also serves every customer without their own
    install_id = Column(String(32))  # random id the helper keeps in a file (stays the same when its token changes)
    enrolled = Column(String(16))  # id of the helper key it joined with by itself (empty: approved by hand / pairing code)
    pc_folder = Column(String(300))  # the folder of videos it watches ("From my PC"); None = the default, "" = off
    pc_state = Column(JSON)  # what it last said about that folder: {folder, exists, videos, at}
    can = Column(String(200))  # job types it says it can do ("all" or e.g. "source,analyze"); empty = an older helper (all, no tickets)
    ip = Column(String(64))
    last_seen = Column(DateTime)
    created_at = Column(DateTime, default=utcnow)


class PcItem(Base):
    """A video in the folder on the owner's PC (app/pcfolder.py). Only its details and a small picture are on the server;
    the file itself comes shortly before its upload and is deleted right after it."""

    __tablename__ = "pc_items"
    id = Column(Integer, primary_key=True)
    sha = Column(String(64), unique=True)  # sha256 of the file: the same video is one item, wherever it is moved
    worker_id = Column(Integer, index=True)  # the helper whose folder has it (the only one asked for the file)
    rel = Column(String(500))  # where it is inside the folder (sub-folder\video.mp4 or a loose file)
    name = Column(String(255))
    folder = Column(String(255))  # its sub-folder ("" for a loose file)
    size = Column(BigInteger)
    duration = Column(Float)
    width = Column(Integer)
    height = Column(Integer)
    info = Column(JSON)  # info.json (+ description.txt) as checked by pcfolder.clean_info; None = no info.json
    thumb = Column(String(10))  # "file" (the folder's thumbnail) | "frame" (a small picture from the video) | None
    state = Column(String(20), default="new")  # new | approved | skipped | blocked | done
    note = Column(String(400))  # what last happened, in plain words
    topic = Column(String(120))
    clip_id = Column(Integer)
    auto_at = Column(DateTime)  # approved by itself (switch on) not before this (a sub-folder may still get its info.json)
    missing_at = Column(DateTime)  # the helper's folder no longer has it
    wanted_at = Column(DateTime)  # the server asked the helper for the file
    lease_at = Column(DateTime)  # a helper took the "send it" job at
    tries = Column(Integer, default=0)
    fetched_at = Column(DateTime)
    moved_at = Column(DateTime)  # its publish time passed before it could go up: moved to a new day
    moves = Column(Integer, default=0)
    uploaded_at = Column(DateTime)
    seen_at = Column(DateTime)
    created_at = Column(DateTime, default=utcnow)


class Alert(Base):
    """Something happened to an uploaded video on YouTube (deleted, rejected for copyright, blocked...)."""

    __tablename__ = "alerts"
    id = Column(Integer, primary_key=True)
    clip_id = Column(Integer, index=True)
    kind = Column(String(30))  # removed | rejected | failed | blocked | restored
    message = Column(Text)
    details = Column(JSON)  # video title/link, my channel, source creator, upload time
    seen = Column(Boolean, default=False)
    created_at = Column(DateTime, default=utcnow)


class StrikeCase(Base):
    """One struck video: a copyright complaint (a claimant / the creator), a Community Guidelines strike, or another
    removal. What the system did about it and what is left for the owner is kept in `data` (see app/strikes.py)."""

    __tablename__ = "strike_cases"
    id = Column(Integer, primary_key=True)
    clip_id = Column(Integer, index=True)  # my clip (empty: a notice from YouTube that matched none of my videos)
    youtube_id = Column(String(32), index=True)  # my video on YouTube
    notice_id = Column(String(64), index=True)  # the Gmail message that opened a case without a clip (never opened twice)
    kind = Column(String(20))  # copyright | guidelines | other
    state = Column(String(60))  # what the video monitor saw (rejected:copyright ...) or "mail"
    status = Column(String(20), default="open")  # open | retracted (the claimant says it is taken back) | solved
    creator_key = Column(String(200), index=True)  # the struck creator's channel id (the never-use list is keyed by it)
    mail_state = Column(String(20))  # none | ready | no_email | sending | sent | interrupted (claimed atomically: never twice)
    data = Column(JSON)  # video, creator, notices, what was done, the mail, the reply, a plain-word log
    created_at = Column(DateTime, default=utcnow)
    updated_at = Column(DateTime, default=utcnow)


class ChannelStat(Base):
    """Snapshot of one of my channels (synced from YouTube every 15 minutes; kept for growth charts)."""

    __tablename__ = "channel_stats"
    id = Column(Integer, primary_key=True)
    destination_id = Column(Integer, index=True)
    at = Column(DateTime, default=utcnow, index=True)
    subscribers = Column(Integer)
    subscribers_hidden = Column(Boolean, default=False)
    views = Column(Integer)
    videos = Column(Integer)


class VideoStat(Base):
    """Latest numbers for each video on my channels (all videos, not only the ones this app uploaded)."""

    __tablename__ = "video_stats"
    video_id = Column(String(32), primary_key=True)
    destination_id = Column(Integer, index=True)
    title = Column(String(300))
    published_at = Column(DateTime)
    privacy = Column(String(20))
    views = Column(Integer, default=0)
    likes = Column(Integer, default=0)
    comments = Column(Integer, default=0)
    views_prev = Column(Integer)  # views at the previous sync (for "new views" right now)
    updated_at = Column(DateTime, default=utcnow)


class Setting(Base):
    __tablename__ = "settings"
    key = Column(String(100), primary_key=True)
    value = Column(Text)


def to_dict(obj) -> dict:
    out = {}
    for c in obj.__table__.columns:
        v = getattr(obj, c.name)
        if c.name == "token":
            continue  # never expose OAuth tokens
        out[c.name] = (v.isoformat() + "Z") if isinstance(v, datetime) else v
    return out


def main_destination(s):
    """The channel new work goes to unless a source says otherwise (chosen in My channels; else the first connected)."""
    row = s.get(Setting, "main_dest")
    d = s.get(Destination, int(row.value)) if row and (row.value or "").isdigit() else None
    return d or s.query(Destination).order_by(Destination.id).first()


def adopt_orphans(s) -> dict:
    """Sources and not-yet-uploaded clips whose channel is missing (never set, or disconnected) go to the main channel.
    Called after a channel is connected/removed and before uploads, so nothing stays stuck."""
    main = main_destination(s)
    if not main:
        return {"sources": 0, "clips": 0}
    ids = [d.id for d in s.query(Destination.id)]
    src = s.query(Channel).filter((Channel.destination_id.is_(None)) | (Channel.destination_id.notin_(ids))).all()
    clips = s.query(Clip).filter(Clip.status.notin_(["uploaded", "uploading"]),
                                 (Clip.destination_id.is_(None)) | (Clip.destination_id.notin_(ids))).all()
    for x in src + clips:
        x.destination_id = main.id
    if src or clips:
        s.commit()
    return {"sources": len(src), "clips": len(clips)}


def get_setting(key: str):
    with SessionLocal() as s:
        row = s.get(Setting, key)
        return row.value if row else None


def set_setting(key: str, value: str):
    with SessionLocal() as s:
        s.merge(Setting(key=key, value=value))
        s.commit()


def migrate(tenant_id: int = tenant.OWNER, metadata=None):
    """Tiny auto-migration: add columns that exist in the models but not in the database yet."""
    from sqlalchemy import inspect, text

    tid = int(tenant_id)
    eng = engine_for(tid)
    sch = None if IS_SQLITE else tenant.schema(tid)  # raw SQL is not translated: name the schema ourselves
    insp = inspect(engine if not IS_SQLITE else eng)
    for table in (metadata or Base.metadata).sorted_tables:
        if not insp.has_table(table.name, schema=sch):
            continue
        existing = {c["name"] for c in insp.get_columns(table.name, schema=sch)}
        for col in table.columns:
            if col.name not in existing:
                ddl = col.type.compile(engine.dialect)
                full = f'"{sch}".{table.name}' if sch else table.name
                with (engine if not IS_SQLITE else eng).begin() as conn:
                    conn.execute(text(f"ALTER TABLE {full} ADD COLUMN {col.name} {ddl}"))
        for col in table.columns:  # an index of a column added above (create_all only makes indexes of new tables)
            if col.index:
                full = f'"{sch}".{table.name}' if sch else table.name
                with (engine if not IS_SQLITE else eng).begin() as conn:
                    conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table.name}_{col.name} ON {full} ({col.name})"))
