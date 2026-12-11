"""Helper PC: make one cinematic food film (job type "film", app/films.py) and send it to the server.

script (local AI via Ollama, validated; else the checked fallback) -> photos (Wikimedia Commons, free licences only,
the channel's own licensed clip frames as a fallback) -> voice (edge-tts, one take per line so the timing is exact)
-> timing.json -> scene plan + scene.py (app/film_plan.py, worker/film_scene_template.py) -> draft frames + automatic
review (empty opener / ending / structure; one new script if it fails) -> sound effects + mix (vendored build_sfx and
mix_soundtrack) -> render with burned-in captions (worker/film_render.py, its own process) -> upload.

The heavy part (Skia) runs in separate processes on half of the processors; if skia-python is missing the helper says
so on every poll (header x-worker-film) and the server gives it no film jobs, everything else keeps working.
"""
import asyncio
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
import wave

ROOT = pathlib.Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor" / "cinematic_film"
SCRIPTS = VENDOR / "scripts"
TEMPLATE = pathlib.Path(__file__).with_name("film_scene_template.py")
RENDER = pathlib.Path(__file__).with_name("film_render.py")
FONTS = ROOT / "fonts"
# no window; normal priority but only half the processors (film_render.py): at below-normal priority a busy PC starved
# the render for hours (measured 29 Nov). CLIPSTUDIO_FILM_PRIORITY=low gives below-normal again.
HIDE = ({"creationflags": 0x08000000 | (0x00004000 if os.environ.get("CLIPSTUDIO_FILM_PRIORITY") == "low" else 0)}
        if os.name == "nt" else {})
MAX_IMAGE = 15 * 1024 * 1024
BAD_TITLE = re.compile(r"(?i)\b(logo|map|flag|coat of arms|diagram|icon|signature|menu|poster|stamp|chart|graph|text|"
                       r"sign|label|packet|package|advert|screenshot|drawing|cartoon|clipart|svg)\b")
_READY = {"at": 0.0, "v": "0:not checked"}
_INSTALL = {"at": 0.0}


def _py_has(mod: str) -> bool:
    import importlib.util

    try:
        return importlib.util.find_spec(mod) is not None
    except (ImportError, ValueError):
        return False


def ready() -> str:
    """'1' when this PC can make films, else '0:<why>' (sent on every poll; ASCII only)."""
    if time.time() - _READY["at"] < 600:
        return _READY["v"]
    if not (SCRIPTS / "engine.py").exists():
        v = "0:film engine files missing (a helper installed from the ZIP: install it with Git to make films)"
    elif not _py_has("skia"):
        v = "0:skia-python is not installed" + (" (installing...)" if _install_running() else "")
        _maybe_install()
    elif not (_py_has("numpy") and _py_has("PIL") and _py_has("edge_tts")):
        v = "0:numpy, pillow or edge-tts missing"
    else:
        v = "1"
    _READY.update(at=time.time(), v=v)
    return v


_inst_thread = [None]


def _install_running() -> bool:
    return bool(_inst_thread[0] and _inst_thread[0].is_alive())


def _maybe_install():
    """skia-python is in worker/requirements.txt (installed when the helper updates); if that failed, try once more
    in the background, at most every 12 hours, wheels only (nothing is compiled, nothing else installed)."""
    if _install_running() or time.time() - _INSTALL["at"] < 12 * 3600:
        return
    _INSTALL["at"] = time.time()

    def go():
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--only-binary=:all:", "skia-python>=87.6"],
                       capture_output=True, timeout=1800, **({"creationflags": 0x08000000} if os.name == "nt" else {}))
        _READY["at"] = 0.0

    _inst_thread[0] = threading.Thread(target=go, daemon=True)
    _inst_thread[0].start()


def ffmpeg_dir(ffmpeg: str) -> pathlib.Path:
    """A folder with a program literally named ffmpeg(.exe) (the vendored scripts call "ffmpeg")."""
    p = pathlib.Path(ffmpeg)
    if p.stem.lower() == "ffmpeg":
        return p.parent
    from app.config import BASE_DATA_DIR

    alias = BASE_DATA_DIR / "bin" / ("ffmpeg" + p.suffix)
    if not alias.exists():
        alias.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, alias)
    return alias.parent


# ---------------------------------------------------------------- 1. the script
def write_script(job: dict, llm_url: str, llm_model: str, use_llm: bool, log, avoid_ai: bool = False) -> dict:
    import httpx

    from app import film_plan as fp

    topic, lang, fmt, structure = job["topic"], job.get("lang") or "en", job.get("format") or "short", job.get("structure") or ""
    if job.get("prefer_seed") and fp.SEED_BY_KEY.get(fp.dish_of(topic)):
        avoid_ai = True  # nobody checks this story before upload: the hand-checked one beats a small AI's guesses
    if use_llm and not avoid_ai:
        prompt = fp.script_prompt(topic, lang, fmt, structure)
        for attempt in range(3):
            try:
                r = httpx.post(f"{llm_url}/api/generate", timeout=900, json={
                    "model": llm_model, "prompt": prompt, "stream": False, "format": "json",
                    "options": {"temperature": 0.5 + 0.1 * attempt, "num_predict": 900 if fmt == "short" else 2600}})
                r.raise_for_status()
                # the last try of a topic without a checked seed script: a shorter AI script beats general lines
                relax = 45 if (attempt == 2 and fmt == "short" and not fp.SEED_BY_KEY.get(fp.dish_of(topic))) else None
                script, probs = fp.validate_script(fp.parse_json(r.json().get("response", "")), topic, lang, fmt, structure, relax)
                if script:
                    log(f"film: the local AI wrote the script ({len(script['lines'])} lines, {structure or 'any'} structure)")
                    return script
                log(f"film: AI script not usable ({'; '.join(probs)[:150]}), asking again")
            except Exception as e:  # noqa: BLE001
                log(f"film: local AI failed ({str(e)[:120]})")
                break
    log("film: using the checked fallback script")
    return fp.fallback_script(topic, lang, fmt, structure)


# ---------------------------------------------------------------- 2. the photos
def _commons():
    sys.path.insert(0, str(SCRIPTS))
    import fetch_commons  # vendored: api() talks only to commons.wikimedia.org

    return fetch_commons


def _download(url: str, dest: pathlib.Path, headers: dict | None = None, allow_any_host: bool = False):
    import httpx
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    if not allow_any_host and not (url.startswith("https://") and host.endswith(".wikimedia.org")):
        raise RuntimeError(f"refused to download from {host}")
    fc = _commons()
    with httpx.stream("GET", url, headers={"User-Agent": fc.UA, **(headers or {})}, timeout=120, follow_redirects=False) as r:
        r.raise_for_status()
        size = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes(1 << 16):
                size += len(chunk)
                if size > MAX_IMAGE:
                    raise RuntimeError("image too large")
                f.write(chunk)


def search_commons(query: str, limit: int = 14) -> list[dict]:
    """Free-licence bitmap photos for a search, in Commons' relevance order (licence checked with the skill's FREE)."""
    fc = _commons()
    for attempt in range(3):  # Commons answers a busy API with {"error": ...} (maxlag / ratelimited): wait and ask again
        r = fc.api(action="query", generator="search", gsrsearch=f"{query} filetype:bitmap", gsrnamespace=6, gsrlimit=limit,
                   prop="imageinfo", iiprop="url|size|mime|extmetadata", iiurlwidth=1600)
        if not r.get("error"):
            break
        time.sleep(5 * (attempt + 1))
    else:
        raise RuntimeError(f"Commons is busy ({str(r.get('error'))[:80]})")
    time.sleep(0.4)  # be gentle with the shared API
    out = []
    for p in sorted((r.get("query") or {}).get("pages", []), key=lambda p: p.get("index", 0)):
        d = fc.info(p)
        if not free_licence(d.get("license") or ""):
            continue  # refuse non-free files
        if (d.get("mime") or "") not in ("image/jpeg", "image/png", "image/webp"):
            continue
        w, h = d.get("w") or 0, d.get("h") or 0
        if w < 700 or h < 500 or not 0.5 <= w / max(1, h) <= 2.3:
            continue
        if BAD_TITLE.search(d.get("title") or ""):
            continue
        out.append(d)
    return out


def free_licence(lic: str) -> bool:
    sys.path.insert(0, str(SCRIPTS))
    try:
        import fetch_commons

        return bool(fetch_commons.FREE.search(lic or ""))
    except ImportError:  # (the same rule, when the vendored file is not there)
        return bool(re.search(r"public domain|^pd\b|^pd-|cc0|cc[- ]by(?!.*\bnc\b)(?!.*\bnd\b)", lic or "", re.I))


def _colourful(path: pathlib.Path) -> float:
    import numpy as np
    from PIL import Image

    a = np.asarray(Image.open(path).convert("RGB").resize((160, 120)), np.float32)
    rg, yb = a[..., 0] - a[..., 1], 0.5 * (a[..., 0] + a[..., 1]) - a[..., 2]
    return float(np.sqrt(rg.std() ** 2 + yb.std() ** 2) + 0.3 * np.sqrt(rg.mean() ** 2 + yb.mean() ** 2) + 0.2 * a.std())


def gather_photos(script: dict, proj: pathlib.Path, job: dict, server: str, headers: dict, log) -> tuple[list[dict], bool]:
    """One photo per line (P01..), the India map when a line names a place. (photos, has_map)."""
    from app import film_plan as fp

    pdir = proj / "assets" / "photos"
    pdir.mkdir(parents=True, exist_ok=True)
    used, photos, cache = set(), [], {}
    dish = fp.dish_of(script["topic"]) or script["topic"]
    frames = list(job.get("frames") or [])

    def candidates(q):
        if q not in cache:
            try:
                cache[q] = search_commons(q)
            except Exception as e:  # noqa: BLE001
                log(f"film: Commons search '{q}' failed ({str(e)[:80]})")
                cache[q] = []
        return [d for d in cache[q] if d["title"] not in used]

    for i, line in enumerate(script["lines"], 1):
        pid = f"P{i:02d}"
        pool = candidates(line.get("search") or dish) or candidates(dish) or candidates(f"{dish} food")
        pick = None
        if pool:
            if i == 1:  # the hook: the most striking of the first three
                tries = []
                for d in pool[:3]:
                    f = pdir / f"cand_{len(tries)}.jpg"
                    try:
                        _download(d["thumb"] or d["url"], f)
                        tries.append((_colourful(f), d, f))
                    except Exception:  # noqa: BLE001
                        continue
                if tries:
                    score, pick, f = max(tries, key=lambda x: x[0])
                    dest = pdir / f"{pid}.jpg"
                    shutil.move(str(f), dest)
                    for _s, _d, other in tries:
                        if other.exists():
                            other.unlink()
            else:
                for d in pool[:4]:
                    try:
                        _download(d["thumb"] or d["url"], pdir / f"{pid}.jpg")
                        pick = d
                        break
                    except Exception:  # noqa: BLE001
                        continue
        if pick:
            used.add(pick["title"])
            photos.append({"id": pid, "file": f"{pid}.jpg", "kind": "photo", "what": pick["title"][5:].rsplit(".", 1)[0][:80],
                           "credit": (pick.get("credit") or "unknown author")[:160], "license": pick.get("license") or "",
                           "license_url": pick.get("license_url") or "", "source": pick.get("source") or "", "license_ok": True})
            time.sleep(0.3)
            continue
        if frames:  # the channel's own licensed clips (CC BY / the creator's permission): credited like the clip
            fr = frames.pop(0)
            try:
                _download(server + fr["url"], pdir / f"{pid}.jpg", headers=headers, allow_any_host=True)
                photos.append({"id": pid, "file": f"{pid}.jpg", "kind": "photo", "what": fr.get("what") or "clip frame",
                               "credit": fr.get("credit") or "", "license": fr.get("license") or "", "source": fr.get("source") or "",
                               "license_ok": True, "own_clip": True})
                continue
            except Exception as e:  # noqa: BLE001
                log(f"film: clip frame failed ({str(e)[:80]})")
    if not photos:
        raise RuntimeError("no free-licence photo was found for this topic on Wikimedia Commons")
    has_map = False
    if any(x.get("place") for x in script["lines"][1:-1]):
        try:
            fc = _commons()
            pages = (fc.api(action="query", titles=fp.INDIA_MAP["commons"], prop="imageinfo", iiprop="url|size|mime|extmetadata",
                            iiurlwidth=1600).get("query") or {}).get("pages", [])
            d = fc.info(pages[0]) if pages and not pages[0].get("missing") else None
            if d and free_licence(d.get("license") or ""):
                _download(d["thumb"], pdir / "MAP.png")
                photos.append({"id": "MAP", "file": "MAP.png", "kind": "color", "what": "India location map",
                               "credit": (d.get("credit") or "")[:160], "license": d.get("license") or "",
                               "license_url": d.get("license_url") or "", "source": d.get("source") or "", "license_ok": True})
                has_map = True
        except Exception as e:  # noqa: BLE001
            log(f"film: India map not used ({str(e)[:80]})")
    return photos, has_map


# ---------------------------------------------------------------- 3. the voice
async def _say(text: str, voice: str, path: str, rate: str):
    import edge_tts

    await edge_tts.Communicate(text, voice, rate=rate).save(path)


def _read_wav(path: pathlib.Path):
    import numpy as np

    with wave.open(str(path), "rb") as w:
        return np.frombuffer(w.readframes(w.getnframes()), np.int16), w.getframerate()


def make_voice(script: dict, voice: str, proj: pathlib.Path, ffmpeg: str, log) -> dict:
    """One take per line (edge-tts), silence trimmed, joined with the pauses; writes audio/narration.m4a and
    audio/timing.json. Returns the timing."""
    import numpy as np

    from app import film_plan as fp

    adir = proj / "audio" / "lines"
    adir.mkdir(parents=True, exist_ok=True)
    trim = ("silenceremove=start_periods=1:start_silence=0:start_threshold=-50dB,areverse,"
            "silenceremove=start_periods=1:start_silence=0:start_threshold=-50dB,areverse")
    durs, parts = [], []
    for i, x in enumerate(script["lines"], 1):
        mp3, wav = adir / f"seg{i:02d}.mp3", adir / f"seg{i:02d}.wav"
        for attempt in range(3):
            try:
                asyncio.run(_say(x["text"], voice, str(mp3), "-3%"))
                break
            except Exception as e:  # noqa: BLE001
                if attempt == 2:
                    raise RuntimeError(f"the voice could not be made: {str(e)[:120]}")
                time.sleep(5)
        subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(mp3), "-af", trim, "-ar", "48000", "-ac", "1", str(wav)],
                       check=True, capture_output=True, **HIDE)
        a, sr = _read_wav(wav)
        durs.append(len(a) / sr)
        parts.append(a)
    timing = fp.timing_from(durs, [x["text"] for x in script["lines"]])
    sr = 48000
    total = int(timing["total_duration"] * sr) + sr
    buf = np.zeros(total, np.int16)
    for seg, a in zip(timing["segments"], parts):
        s = int(seg["start"] * sr)
        buf[s:s + len(a)] = a[: total - s]
    raw = proj / "audio" / "narration_raw.wav"
    with wave.open(str(raw), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(buf[: int(timing["total_duration"] * sr)].tobytes())
    subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(raw), "-af", "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000",
                    "-ar", "48000", "-c:a", "aac", "-b:a", "192k", str(proj / "audio" / "narration.m4a")],
                   check=True, capture_output=True, **HIDE)
    (proj / "audio" / "timing.json").write_text(json.dumps(timing, indent=1), encoding="utf-8")
    log(f"film: voice {voice}, {len(durs)} lines, {timing['total_duration']:.1f}s")
    return timing


# ---------------------------------------------------------------- 4. assets, scene, review
def prepare(script: dict, photos: list, has_map: bool, timing: dict, proj: pathlib.Path, fmt: str, seed: int) -> dict:
    from app import film_plan as fp

    fdir = proj / "fonts"
    fdir.mkdir(exist_ok=True)
    for role, name in (("cond", "Anton-Regular.ttf"), ("label", "NotoSans-Bold.ttf"), ("labelm", "NotoSans-Bold.ttf")):
        dst = fdir / f"{role}.ttf"
        if (FONTS / name).exists() and not (dst.exists() and dst.stat().st_size == (FONTS / name).stat().st_size):
            shutil.copyfile(FONTS / name, dst)
    (proj / "photos.json").write_text(json.dumps({"grade": "natural", "photos": photos, "recreations": []}, indent=1,
                                                 ensure_ascii=False), encoding="utf-8")
    sys.path.insert(0, str(SCRIPTS))
    import prep_assets  # vendored: grades the photos into one look, makes the board textures (numpy + Pillow only)

    prep = proj / "assets" / "prep"
    prep.mkdir(parents=True, exist_ok=True)
    prep_assets.textures(prep)
    prep_assets.prep_photos(proj, "natural")
    meta = json.loads((prep / "photos" / "meta.json").read_text(encoding="utf-8"))
    plan = fp.scene_plan(script, timing, meta, fmt, seed=seed, has_map=has_map and "MAP" in meta)
    (proj / "scene_plan.json").write_text(json.dumps(plan, indent=1), encoding="utf-8")
    shutil.copyfile(TEMPLATE, proj / "scene.py")
    (proj / "script.json").write_text(json.dumps(fp.to_skill_script(script), indent=1, ensure_ascii=False), encoding="utf-8")
    (proj / "credits.md").write_text(fp.credits_md(photos), encoding="utf-8")
    ex = fp.story_export(script, timing, fmt, prompts=True)  # the beat table + free prompts, kept next to the film
    (proj / "story.md").write_text(f"# {ex['title']}\n\nStory ({ex['structure_name']}): {ex['story']}\n\n{ex['table']}\n\n"
                                   f"## Painterly prompts (optional, for any free tool)\n\n" + "\n\n".join(ex["prompts"]["plates"])
                                   + f"\n\n```text\n{ex['prompts']['master']}\n```\n", encoding="utf-8")
    return plan


def fmt_of(size: str) -> str:
    w, h = map(int, size.split("x"))
    return "short" if h > w else "long"


def render_size(fmt: str) -> str:
    """Draw size: the full size on a PC with more than 4 logical processors (or CLIPSTUDIO_FILM_RENDER=full), else 2/3
    of it, scaled up once at the end (a 2-core laptop draws a 45 s Short in well under an hour this way)."""
    from app import film_plan as fp

    w, h = fp.FORMATS[fmt]["size"]
    mode = os.environ.get("CLIPSTUDIO_FILM_RENDER", "auto")
    if mode == "full" or (mode == "auto" and (os.cpu_count() or 2) > 4):
        return f"{w}x{h}"
    return f"{w * 2 // 3}x{h * 2 // 3}"


def _render_cmd(proj: pathlib.Path, ffmpeg: str, *extra) -> list:
    fast = ["--fast"] if "--render-size" in extra and extra[list(extra).index("--render-size") + 1] !=         extra[list(extra).index("--size") + 1] else []
    return [sys.executable, str(RENDER), "--project", str(proj), "--ffmpeg", ffmpeg, *extra, *fast]


def _run(cmd, timeout, env=None):
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, env=env, **HIDE)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or "failed")[-500:])
    return r


def frame_checks(paths: list[pathlib.Path]) -> tuple[float, float]:
    """(mean absolute change between the first two frames, share of black frames)."""
    import numpy as np
    from PIL import Image

    arrs = [np.asarray(Image.open(p).convert("L").resize((270, 480)), np.float32) for p in paths]
    change = float(np.abs(arrs[0] - arrs[1]).mean()) if len(arrs) > 1 else 99.0
    black = sum(1 for a in arrs if a.mean() < 12) / max(1, len(arrs))
    return change, black


def draft_review(script: dict, timing: dict, plan: dict, proj: pathlib.Path, ffmpeg: str, size: str, cap: str, last: str | None):
    """Stills of the opening, every line's key moment and the final hold (the skill's look test), then the cheap checks."""
    from app import film_plan as fp

    segs = timing["segments"]
    ts = [0.0, 1.0] + [round((s["start"] + s["end"]) / 2, 2) for s in segs] + [round(timing["total_duration"] - 0.6, 2)]
    _run(_render_cmd(proj, ffmpeg, "--size", size, "--render-size", render_size(fmt_of(size)), "--captions", cap,
                     "--probe", ",".join(f"{t:.2f}" for t in ts)), 3600)
    pdir = proj / "out" / "probe"
    change, black = frame_checks([pdir / f"t{t:07.2f}.png" for t in ts])
    hold = timing["total_duration"] - segs[-1]["end"]
    return fp.review(script, timing, change, hold, last, black), ts


# ---------------------------------------------------------------- the owner's story: chosen photos, progress
def chosen_photos(chosen: list, proj: pathlib.Path, server: str, headers: dict, log) -> list[dict]:
    """The photos the owner picked on the card (one per line, None = no photo for that line), downloaded again."""
    pdir = proj / "assets" / "photos"
    pdir.mkdir(parents=True, exist_ok=True)
    out = []
    for i, d in enumerate(chosen or [], 1):
        if not d:
            continue
        pid = f"P{i:02d}"
        try:
            if d.get("own_clip"):
                _download(server + d["url"], pdir / f"{pid}.jpg", headers=headers, allow_any_host=True)
            else:
                if not free_licence(d.get("license") or ""):
                    continue
                _download(d.get("thumb") or d["url"], pdir / f"{pid}.jpg")
        except Exception as e:  # noqa: BLE001
            log(f"film: chosen photo {pid} failed ({str(e)[:80]})")
            continue
        out.append({"id": pid, "file": f"{pid}.jpg", "kind": "photo", "what": d.get("what") or (d.get("title") or "")[5:80],
                    "credit": d.get("credit") or "", "license": d.get("license") or "", "license_url": d.get("license_url") or "",
                    "source": d.get("source") or "", "license_ok": True, "own_clip": bool(d.get("own_clip"))})
    return out


def india_map(proj: pathlib.Path, log) -> dict | None:
    from app import film_plan as fp

    try:
        fc = _commons()
        pages = (fc.api(action="query", titles=fp.INDIA_MAP["commons"], prop="imageinfo", iiprop="url|size|mime|extmetadata",
                        iiurlwidth=1600).get("query") or {}).get("pages", [])
        d = fc.info(pages[0]) if pages and not pages[0].get("missing") else None
        if d and free_licence(d.get("license") or ""):
            (proj / "assets" / "photos").mkdir(parents=True, exist_ok=True)
            _download(d["thumb"], proj / "assets" / "photos" / "MAP.png")
            return {"id": "MAP", "file": "MAP.png", "kind": "color", "what": "India location map", "credit": (d.get("credit") or "")[:160],
                    "license": d.get("license") or "", "license_url": d.get("license_url") or "", "source": d.get("source") or "",
                    "license_ok": True}
    except Exception as e:  # noqa: BLE001
        log(f"film: India map not used ({str(e)[:80]})")
    return None


def render_with_progress(cmd: list, proj: pathlib.Path, frames: int, prog, timeout: float):
    """The render, telling the card "rendering n%" every ~30 s (from the workers' frame counts)."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", **HIDE)
    out_lines = []

    def pump():
        for line in p.stdout:
            out_lines.append(line)

    th = threading.Thread(target=pump, daemon=True)
    th.start()
    t0, last = time.time(), 0.0
    while p.poll() is None:
        time.sleep(3)
        if time.time() - t0 > timeout:
            p.kill()
            raise RuntimeError("the render took too long")
        if prog and time.time() - last > 30:
            last = time.time()
            done = 0
            for f in (proj / "out" / "chunks").glob("*.prog"):
                try:
                    done += int(f.read_text(encoding="utf-8") or 0)
                except (OSError, ValueError):
                    pass
            prog(f"rendering on the PC {min(99, done * 100 // max(1, frames))}%", min(99, done * 100 // max(1, frames)))
    th.join(timeout=5)
    if p.returncode != 0:
        raise RuntimeError("".join(out_lines)[-500:] or "the render failed")


# ---------------------------------------------------------------- the whole film
def make(job: dict, work: pathlib.Path, ffmpeg: str, llm: tuple, log, prog=None) -> dict:
    """Make the film in `work`; returns {"video": path, "meta": {...}}. Raises with a plain reason.
    job["script"] / job["photos"]: the story and photo picks the owner checked on the card (used as they are)."""
    from app import film_plan as fp

    prog = prog or (lambda stage, pct=None: None)
    t_start = time.time()
    fmt = job.get("format") or "short"
    size = "x".join(map(str, fp.FORMATS[fmt]["size"]))
    rsize = render_size(fmt)
    cap = "short" if fmt == "short" else "highlighter"
    voice = job.get("voice") or fp.VOICES.get(job.get("lang") or "en", fp.VOICES["en"])
    env = {**os.environ, "PATH": str(ffmpeg_dir(ffmpeg)) + os.pathsep + os.environ.get("PATH", ""), "PYTHONUTF8": "1"}
    seed = int(job.get("clip_id") or 1)
    owner = isinstance(job.get("script"), dict) and job["script"].get("lines")
    reviews = []
    for attempt in range(1 if owner else 2):  # a draft that fails the review gets one new script (never the owner's)
        proj = work / f"try{attempt}"
        shutil.rmtree(proj, ignore_errors=True)
        proj.mkdir(parents=True)
        if owner:
            script = fp.annotate({**job["script"], "topic": job["script"].get("topic") or job.get("topic", "")})
        else:
            prog("writing the story")
            script = write_script(job, llm[0], llm[1], llm[2], log, avoid_ai=attempt > 0 and reviews and reviews[-1].get("ai"))
            if attempt and job.get("last_structure") and script.get("structure") == job.get("last_structure"):
                script["structure"] = fp.next_structure(job.get("last_structure"), None, seed)
        prog("finding photos")
        if owner and job.get("photos") is not None:
            photos = chosen_photos(job["photos"], proj, job.get("_server", ""), job.get("_headers", {}), log)
            m = india_map(proj, log) if any(x.get("place") for x in script["lines"][1:-1]) else None
            has_map = m is not None
            photos += [m] if m else []
            if not [p for p in photos if p["id"] != "MAP"]:
                photos, has_map = gather_photos(script, proj, job, job.get("_server", ""), job.get("_headers", {}), log)
        else:
            photos, has_map = gather_photos(script, proj, job, job.get("_server", ""), job.get("_headers", {}), log)
        prog("making the voice")
        timing = make_voice(script, voice, proj, ffmpeg, log)
        plan = prepare(script, photos, has_map, timing, proj, fmt, seed + attempt)
        prog("checking the draft frames")
        probs, probe_ts = draft_review(script, timing, plan, proj, ffmpeg, size, cap, None if owner else job.get("last_structure"))
        reviews.append({"try": attempt, "problems": probs, "ai": script.get("source") == "ai"})
        if not probs:
            break
        log(f"film: draft review found: {'; '.join(probs)[:200]}" + (" - writing a new script" if attempt == 0 and not owner else ""))
    t_draft = time.time()
    prog("sound effects and mix")
    _run(_render_cmd(proj, ffmpeg, "--cues"), 600)
    _run([sys.executable, str(SCRIPTS / "build_sfx.py"), "--project", str(proj)], 900, env)
    _run([sys.executable, str(SCRIPTS / "mix_soundtrack.py"), "--project", str(proj), "--lufs", "-14", "--sfx-db", "-9"], 900, env)
    out = proj / "out" / "film.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    t_render = time.time()
    prog("rendering on the PC 0%", 0)
    render_with_progress(_render_cmd(proj, ffmpeg, "--size", size, "--render-size", rsize, "--captions", cap, "--out", str(out),
                                     "--audio", "audio/mix.m4a"), proj, int(timing["total_duration"] * 30), prog, 6 * 3600)
    render_s = time.time() - t_render
    # the finished file: the first second must move, and it must not be black
    chk = []
    for k, t in enumerate((0.0, 1.0, max(0.0, timing["total_duration"] / 2))):
        p = proj / "out" / f"final_{k}.png"
        subprocess.run([ffmpeg, "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(out), "-frames:v", "1", str(p)],
                       capture_output=True, **HIDE)
        if p.exists():
            chk.append(p)
    change, black = frame_checks(chk) if len(chk) >= 2 else (None, None)
    final_probs = fp.review(script, timing, change, timing["total_duration"] - timing["segments"][-1]["end"], None, black)
    if any(p.startswith("empty opener") or "black" in p for p in final_probs):
        raise RuntimeError("the finished film failed the check: " + "; ".join(final_probs))
    story = fp.story_export(script, timing, fmt, prompts=False)
    meta = {"script": script, "timing": {"total_duration": timing["total_duration"], "segments": timing["segments"]},
            "photos": photos, "credits_md": fp.credits_md(photos), "voice": voice, "render_s": round(render_s, 1),
            "total_s": round(time.time() - t_start, 1), "draft_s": round(t_draft - t_start, 1), "review": reviews,
            "structure": script.get("structure"), "story": story["story"], "size": size, "render_size": rsize,
            "frames": [str(p) for p in sorted((proj / "out" / "probe").glob("*.png"))]}
    log(f"film: made in {meta['total_s']:.0f}s (render {render_s:.0f}s), {timing['total_duration']:.1f}s long")
    return {"video": out, "meta": meta, "project": proj}


def _thumb_bytes(path: pathlib.Path) -> bytes:
    import io

    from PIL import Image

    im = Image.open(path).convert("RGB")
    im.thumbnail((360, 360))
    b = io.BytesIO()
    im.save(b, "JPEG", quality=82)
    return b.getvalue()


def write_story(job: dict, work: pathlib.Path, llm: tuple, log, prog=None) -> dict:
    """The story stage: the script, up to 3 free photo choices per line (small previews), a voice sample of the first
    lines. Returns {"meta", "pics": {name: bytes}}."""
    from app import film_plan as fp

    prog = prog or (lambda stage, pct=None: None)
    prog("writing the story")
    script = write_script(job, llm[0], llm[1], llm[2], log)
    work.mkdir(parents=True, exist_ok=True)
    prog("finding photos")
    dish = fp.dish_of(script.get("topic") or job.get("topic", "")) or job.get("topic", "")
    cache, used, cands, pics, choice = {}, set(), [], {}, []
    frames = list(job.get("frames") or [])
    for i, line in enumerate(script["lines"]):
        pool = []
        for q in (line.get("search") or dish, dish):
            if q not in cache:
                try:
                    cache[q] = search_commons(q)
                except Exception as e:  # noqa: BLE001
                    log(f"film: Commons search '{q}' failed ({str(e)[:80]})")
                    cache[q] = []
            pool += [d for d in cache[q] if d["title"] not in used and d["title"] not in {x["title"] for x in pool}]
            if len(pool) >= 3:
                break
        row, scores = [], []
        for d in pool[:3]:
            f = work / f"c{i}_{len(row)}.jpg"
            try:
                _download(d["thumb"] or d["url"], f)
                pics[f"p{i}_{len(row)}.jpg"] = _thumb_bytes(f)
                scores.append(_colourful(f))
            except Exception:  # noqa: BLE001
                continue
            row.append({"title": d["title"], "url": d.get("url") or "", "thumb": d.get("thumb") or "", "credit": (d.get("credit") or "")[:160],
                        "license": d.get("license") or "", "license_url": d.get("license_url") or "", "source": d.get("source") or "",
                        "w": d.get("w") or 0, "h": d.get("h") or 0, "what": d["title"][5:].rsplit(".", 1)[0][:80]})
        if not row and frames:  # the channel's own licensed clips
            fr = frames.pop(0)
            f = work / f"c{i}_0.jpg"
            try:
                _download(job.get("_server", "") + fr["url"], f, headers=job.get("_headers", {}), allow_any_host=True)
                pics[f"p{i}_0.jpg"] = _thumb_bytes(f)
                row.append({"title": "", "url": fr["url"], "thumb": "", "credit": fr.get("credit") or "", "license": fr.get("license") or "",
                            "source": fr.get("source") or "", "what": fr.get("what") or "clip frame", "own_clip": True})
                scores.append(0)
            except Exception:  # noqa: BLE001
                pass
        pick = (max(range(len(row)), key=lambda k: scores[k]) if (i == 0 and row) else 0) if row else None
        if row:
            used.add(row[pick]["title"])
        cands.append(row)
        choice.append(pick)
    prog("making a voice sample")
    try:
        sample = " ".join(x["text"] for x in script["lines"][:2])
        asyncio.run(_say(sample, job.get("voice") or fp.VOICES.get(job.get("lang") or "en", fp.VOICES["en"]), str(work / "voice.mp3"), "-3%"))
        pics["voice.mp3"] = (work / "voice.mp3").read_bytes()
    except Exception as e:  # noqa: BLE001
        log(f"film: voice sample skipped ({str(e)[:80]})")
    return {"meta": {"script": script, "candidates": cands, "choice": choice}, "pics": pics}


def run(job: dict, server: str, headers: dict, ffmpeg: str, llm: tuple, data_dir: pathlib.Path, log, post, tell_failed):
    """The helper's film job: the story (POST /api/worker/film-story/<clip>) or the video (POST /api/worker/film/<clip>),
    or tell the server why not. Progress goes to the card on the way."""
    import httpx

    cid = job["clip_id"]
    work = data_dir / "films" / f"c{cid}-{int(time.time())}"

    def prog(stage, pct=None):
        try:
            httpx.post(f"{server}/api/worker/film-progress/{cid}", headers=headers, json={"stage": stage, "pct": pct}, timeout=20)
        except Exception:  # noqa: BLE001  (progress is only for the card)
            pass

    try:
        why = ready()
        if why != "1":
            raise RuntimeError(why[2:])
        if job.get("stage") == "story":
            log(f"film {cid}: writing the story of “{job.get('topic')}”")
            res = write_story({**job, "_server": server, "_headers": headers}, work, llm, log, prog)
            files = [("pics", (name, data, "audio/mpeg" if name.endswith(".mp3") else "image/jpeg")) for name, data in res["pics"].items()]
            for i in range(3):
                try:
                    r = httpx.post(f"{server}/api/worker/film-story/{cid}", headers=headers, timeout=300, files=files,
                                   data={"meta": json.dumps(res["meta"], ensure_ascii=False)})
                    break
                except httpx.TransportError:
                    if i == 2:
                        raise
                    time.sleep(10 * (i + 1))
            log(f"film {cid}: story sent ({len(res['meta']['script']['lines'])} lines) -> {r.status_code}")
            return
        log(f"film {cid}: making “{job.get('topic')}” ({job.get('format')})")
        res = make({**job, "_server": server, "_headers": headers}, work, ffmpeg, llm, log, prog)
        prog("uploading the film to the server", 100)
        meta = {k: v for k, v in res["meta"].items() if k != "frames"}
        with open(res["video"], "rb") as f:
            r = post(f"{server}/api/worker/film/{cid}", headers, timeout=1800,
                     files={"file": ("film.mp4", f, "video/mp4")}, data={"meta": json.dumps(meta, ensure_ascii=False)})
        log(f"film {cid}: sent ({res['video'].stat().st_size // 1024} KB) -> {r.status_code}")
    except Exception as e:  # noqa: BLE001
        log(f"film {cid}: failed: {str(e)[:200]}")
        tell_failed(cid, "film", str(e)[:300], headers)
    finally:  # keep the last 3 film folders on this PC (frames to look at), the rest go
        try:
            olds = sorted((data_dir / "films").glob("c*"), key=lambda p: p.stat().st_mtime)
            for p in olds[:-3]:
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass
