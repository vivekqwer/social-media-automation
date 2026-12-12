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
    elif not _py_has("uharfbuzz"):  # Devanagari words and captions are shaped with HarfBuzz
        v = "0:uharfbuzz is not installed" + (" (installing...)" if _install_running() else "")
        _maybe_install()
    else:
        v = "1"
    _READY.update(at=time.time(), v=v)
    return v


_inst_thread = [None]


def ready_header(token: str | None) -> str:
    """The x-worker-film value: ready() plus ";omni=<voices>" when this PC has the owner's saved voices AND this is the
    owner's helper (never a customer's: the voices are CC-BY-NC)."""
    v = ready()
    if v == "1" and owner_token({"x-worker-token": token or ""}):
        have = omni_available()
        if have:
            v += ";omni=" + ",".join(have)
    return v


def _install_running() -> bool:
    return bool(_inst_thread[0] and _inst_thread[0].is_alive())


def _maybe_install():
    """skia-python is in worker/requirements.txt (installed when the helper updates); if that failed, try once more
    in the background, at most every 12 hours, wheels only (nothing is compiled, nothing else installed)."""
    if _install_running() or time.time() - _INSTALL["at"] < 12 * 3600:
        return
    _INSTALL["at"] = time.time()

    def go():
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--only-binary=:all:", "skia-python>=87.6", "uharfbuzz>=0.40"],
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
        if BAD_TITLE.search(d.get("title") or "") or _blocked(d.get("title") or ""):
            continue
        out.append(d)
    return out


BLOCKED = {"words": ""}  # the channel's blocked words for this film (job["blocked"]): Commons files named with one are never used


def _blocked(title: str) -> bool:
    from app import film_plan as fp

    return bool(BLOCKED["words"]) and bool(fp.blocked_in(title, BLOCKED["words"]))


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
    omni = None
    if voice.startswith("omni:"):  # the owner's saved voice: one model load, one take per line (worker/omni_lines.py)
        omni = omni_lines([x["text"] for x in script["lines"]], voice[5:], adir / "omni", log)
    for i, x in enumerate(script["lines"], 1):
        mp3, wav = adir / f"seg{i:02d}.mp3", adir / f"seg{i:02d}.wav"
        if omni is not None:
            subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(omni[i - 1]), "-af", trim, "-ar", "48000", "-ac", "1", str(wav)],
                           check=True, capture_output=True, **HIDE)
            a, sr = _read_wav(wav)
            durs.append(len(a) / sr)
            parts.append(a)
            continue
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
    if job.get("style") == "footage":
        return make_footage(job, work, ffmpeg, llm, log, prog)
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
        timing, voice = voice_or_standard(script, voice, proj, ffmpeg, log, job, {})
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
    (proj / "credits.md").write_text(fp.credits_md(photos, voice), encoding="utf-8")
    meta = {"script": script, "timing": {"total_duration": timing["total_duration"], "segments": timing["segments"]},
            "photos": photos, "credits_md": fp.credits_md(photos, voice), "voice": voice, "render_s": round(render_s, 1),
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


# ---------------------------------------------------------------- the footage film: real camera video underneath
OMNI_STUDIO = pathlib.Path(os.environ.get("CLIPSTUDIO_VOICESTUDIO", r"D:\voicestudio"))
OMNI_SCRIPT = pathlib.Path(__file__).with_name("omni_lines.py")
MAX_VIDEO = 150 * 1024 * 1024


def omni_available() -> list[str]:
    """The owner's saved OmniVoice voices on this PC (D:\\voicestudio), or []. Their weights are CC-BY-NC: they are only
    used for the owner's own channel (the server never offers them to a customer; run_voice() checks the token too)."""
    try:
        meta = json.loads((OMNI_STUDIO / "voices" / "voices.json").read_text(encoding="utf-8"))
        py = OMNI_STUDIO / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        return [v for v in ("male_deep", "female_sweet") if v in meta and py.exists()]
    except (OSError, ValueError):
        return []


def owner_token(headers: dict | None) -> bool:
    """A customer's helper token starts with "t<number>." (app/workers.py tenant_of); the owner's does not."""
    tok = str((headers or {}).get("x-worker-token") or "")
    return bool(tok) and not re.match(r"^t\d{1,9}\.", tok)


OMNI_S_PER_CHAR = 10.5  # measured 30 Nov: 483 characters (7 Hindi lines) in 5,076 s incl. the model load, CPU shared


class OmniTimeout(RuntimeError):
    """The saved voice ran past its time: the film is made with the standard voice instead (never OmniVoice again)."""

    def __init__(self, msg: str, seconds: float):
        super().__init__(msg)
        self.seconds = seconds


OMNI_GAVE_UP: set = set()  # films (clip ids) whose saved voice timed out on this PC: their next try uses edge-tts at once


def omni_timeout(texts: list[str]) -> float:
    """Twice the measured time for this much text (+10 min for the model load): longer text, longer wait."""
    return 600 + 2 * OMNI_S_PER_CHAR * sum(len(t) for t in texts)


def _kill_tree(proc):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, **HIDE)
        else:
            proc.kill()
    finally:
        try:
            proc.wait(timeout=30)
        except Exception:  # noqa: BLE001
            pass


def voice_or_standard(script: dict, voice: str, proj: pathlib.Path, ffmpeg: str, log, job: dict, times: dict) -> tuple[dict, str]:
    """The narration (timing) and the voice really used: the saved voice, or after it timed out once for this film the
    standard edge-tts voice of the film's language (the credits then say so; the time spent counts in total_s)."""
    from app import film_plan as fp

    std = fp.VOICES.get(job.get("lang") or "en", fp.VOICES["en"])
    if voice.startswith("omni:") and job.get("clip_id") in OMNI_GAVE_UP:
        log("film: the saved voice timed out for this film before: the standard voice")
        voice = std
    try:
        return make_voice(script, voice, proj, ffmpeg, log), voice
    except OmniTimeout as e:
        OMNI_GAVE_UP.add(job.get("clip_id"))
        times["omni_timeout_s"] = round(e.seconds)
        log(f"film: {e} - made with the standard voice {std} instead")
        return make_voice(script, std, proj, ffmpeg, log), std


def omni_lines(texts: list[str], voice: str, out: pathlib.Path, log, timeout: float | None = None) -> list[pathlib.Path]:
    """One take per line in a saved voice (worker/omni_lines.py in the OmniVoice venv, one at a time)."""
    out.mkdir(parents=True, exist_ok=True)
    lj = out / "lines.json"
    lj.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    py = OMNI_STUDIO / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    env = {**os.environ, "HF_HOME": os.environ.get("HF_HOME", r"D:\DevCache\huggingface"), "PYTHONUTF8": "1"}
    timeout = timeout or omni_timeout(texts)
    t0 = time.time()
    one = ["--one-take"] if os.environ.get("CLIPSTUDIO_OMNI_PER_LINE") != "1" else []  # one take + cut at the pauses
    proc = subprocess.Popen([str(py), str(OMNI_SCRIPT), "--studio", str(OMNI_STUDIO), "--voice", voice, "--lines", str(lj),
                             "--out", str(out), *one], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            encoding="utf-8", errors="replace", env=env, **HIDE)
    try:
        so, se = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)  # the venv's python.exe starts the real interpreter as a child: end both
        raise OmniTimeout(f"the saved voice took longer than {timeout / 60:.0f} min", time.time() - t0)
    files = [out / f"seg{i:02d}.wav" for i in range(1, len(texts) + 1)]
    if proc.returncode != 0 or not all(f.exists() for f in files):
        raise RuntimeError("the saved voice could not be made: " + (se or so or "")[-300:])
    log(f"film: voice {voice} (OmniVoice) for {len(texts)} lines in {time.time() - t0:.0f}s")
    return files


def search_commons_videos(query: str, limit: int = 10, must: list[str] | None = None) -> list[dict]:
    """Free-licence videos on Wikimedia Commons (the skill's licence rule), with a transcode near 720p. Commons search
    also matches descriptions, so a video counts only when its title names the dish (must)."""
    fc = _commons()
    for attempt in range(3):
        r = fc.api(action="query", generator="search", gsrsearch=f"{query} filetype:video", gsrnamespace=6, gsrlimit=limit,
                   prop="videoinfo", viprop="url|size|mime|extmetadata|derivatives")
        if not r.get("error"):
            break
        time.sleep(5 * (attempt + 1))
    time.sleep(0.4)
    out = []
    for p in sorted((r.get("query") or {}).get("pages", []), key=lambda p: p.get("index", 0)):
        vi = (p.get("videoinfo") or [{}])[0]
        md = vi.get("extmetadata", {})
        g = lambda k: fc.text(md.get(k, {}).get("value", ""))  # noqa: E731
        lic = g("LicenseShortName") or g("UsageTerms")
        if not free_licence(lic) or BAD_TITLE.search(p.get("title") or "") or _blocked(p.get("title") or ""):
            continue
        if must and not any(m.lower() in (p.get("title") or "").lower() for m in must):
            continue  # (e.g. "Caravaggio's cliffhangers" matched "samosa" somewhere in its description)
        ders = [d for d in vi.get("derivatives") or [] if str(d.get("src", "")).startswith("https://") and
                ("webm" in str(d.get("type")) or "mp4" in str(d.get("type"))) and 300 <= int(d.get("height") or 0) <= 1080]
        if not ders:
            continue
        d = min(ders, key=lambda d: abs(int(d.get("height") or 0) - 720))
        dur = float(vi.get("duration") or 0)
        if dur and not 3 <= dur <= 900:
            continue
        out.append({"title": p.get("title"), "url": d["src"], "source": vi.get("descriptionurl"), "license": lic,
                    "license_url": g("LicenseUrl"), "credit": (g("Artist") or g("Credit") or "unknown author")[:160],
                    "dur": dur, "what": (p.get("title") or "")[5:].rsplit(".", 1)[0][:80]})
    return out


def picture_box(path: pathlib.Path, ffmpeg: str, dur: float) -> str:
    """'crop=w:h:x:y,' that removes black bars (a phone video inside a wide frame on Commons, letterboxing), from three
    frames of the video; '' when there are none."""
    import numpy as np

    boxes = []
    for f in (0.3, 0.5, 0.7):
        r = subprocess.run([ffmpeg, "-v", "error", "-ss", f"{dur * f:.2f}", "-i", str(path), "-frames:v", "1", "-f", "rawvideo",
                            "-pix_fmt", "gray", "-vf", "scale=320:-2", "-"], capture_output=True, **HIDE)
        a = np.frombuffer(r.stdout, np.uint8)
        if a.size < 320 * 10:
            continue
        a = a.reshape(-1, 320).astype(np.float32)
        cols, rows = np.where(a.mean(axis=0) > 14)[0], np.where(a.mean(axis=1) > 14)[0]
        if cols.size and rows.size:
            boxes.append((cols[0], rows[0], cols[-1] + 1, rows[-1] + 1, a.shape[0]))
    if not boxes:
        return ""
    x0, y0 = max(b[0] for b in boxes), max(b[1] for b in boxes)
    x1, y1 = min(b[2] for b in boxes), min(b[3] for b in boxes)
    h_all = boxes[0][4]
    if (x1 - x0) > 0.97 * 320 and (y1 - y0) > 0.97 * h_all or x1 - x0 < 40 or y1 - y0 < 40:
        return ""
    return (f"crop=iw*{(x1 - x0) / 320:.4f}:ih*{(y1 - y0) / h_all:.4f}:iw*{x0 / 320:.4f}:ih*{y0 / h_all:.4f},")


def _duration(path: pathlib.Path, ffmpeg: str) -> float:
    r = subprocess.run([ffmpeg, "-i", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace", **HIDE)
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr or "")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


def gather_footage(script: dict, job: dict, proj: pathlib.Path, ffmpeg: str, log, prog) -> list[dict]:
    """Real food footage for the film: sections of the channel's own licensed source videos about the dish (downloaded
    here, credited like the clip) and free-licence Commons videos (credited); photos only fill what is missing."""
    from app import film_plan as fp

    fdir = proj / "footage"
    fdir.mkdir(parents=True, exist_ok=True)
    out = []
    refs = sorted(job.get("footage") or [], key=lambda x: not x.get("dish_match"))[:4]
    for i, ref in enumerate(refs):
        prog(f"downloading footage {i + 1} of {len(refs)} (your licensed clips)")
        try:
            from app.ingest import download_section

            p = _yt(download_section, ref["video_id"], float(ref["start"]), float(ref["end"]), fdir / f"own{i}")
            d = _duration(p, ffmpeg)
            if d >= 2.0:
                out.append({"id": f"own{i}", "kind": "video", "path": str(p), "dur": max(0.0, d - 0.6), "skip": 0.5,
                            "box": picture_box(p, ffmpeg, d),
                            "dish_match": bool(ref.get("dish_match")), "own_clip": True, "credit": ref.get("credit", ""),
                            "license": ref.get("license", ""), "source": ref.get("source", ""), "what": ref.get("what", "")})
        except YTBlocked:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"film: own footage {ref.get('video_id')} not downloaded ({str(e)[:100]})")
    dish = fp.dish_of(script.get("topic") or job.get("topic", "")) or job.get("dish") or ""
    queries = [q for q in dict.fromkeys([dish, f"{dish} food" if dish else "", f"{dish} cooking" if dish else ""]) if q]
    must = [dish.split()[0]] if dish else []
    must += [k for k, v in fp.HI_DISH.items() if v == dish]
    got = 0
    for q in queries:
        if got >= 3:
            break
        try:
            vids = search_commons_videos(q, must=must)
        except Exception as e:  # noqa: BLE001
            log(f"film: Commons video search '{q}' failed ({str(e)[:80]})")
            continue
        for v in vids:
            if got >= 3 or any(x.get("title") == v["title"] for x in out):
                continue
            prog(f"downloading Commons footage {got + 1}")
            dest = fdir / f"cv{got}.webm"
            try:
                _download_big(v["url"], dest)
                d = _duration(dest, ffmpeg)
            except Exception as e:  # noqa: BLE001
                log(f"film: Commons video not used ({str(e)[:80]})")
                continue
            if d < 2.0:
                continue
            out.append({"id": f"cv{got}", "kind": "video", "path": str(dest), "dur": d, "skip": 0.0, "title": v["title"],
                        "box": picture_box(dest, ffmpeg, d),
                        "dish_match": bool(dish) and dish.split()[0] in (v["title"] or "").lower(), "credit": v["credit"],
                        "license": v["license"], "license_url": v.get("license_url", ""), "source": v["source"], "what": v["what"]})
            got += 1
    return out


# ---------------------------------------------------------------- YouTube's bot check (the helper's own wait)
class YTBlocked(RuntimeError):
    """YouTube answered with its bot check (or this PC is waiting after one): the film stops asking YouTube at once and
    tells the server, which gives the try back and pauses every download of the account (app/botpause.py)."""


# clipstudio_worker.start_film puts its own yt_held / yt_blocked / yt_fine here: ONE wait for clips and films alike
YT_GATE = {"held": lambda: False, "blocked": lambda: None, "fine": lambda: None, "slot": __import__("contextlib").nullcontext}
BOT_TEXT = "YouTube is asking this PC to prove it is not a robot (bot check). Not asked again for now."


def _yt(fn, *a, **k):
    """Every download of this file that asks YouTube goes through here (never while the helper waits after a bot check;
    a bot-check answer starts that wait for all of the helper's jobs and stops the film)."""
    with YT_GATE["slot"]():  # the PC's single YouTube turn (clip downloads wait for it too), 5-20 s after the last one
        if YT_GATE["held"]():  # (checked inside the turn: a clip download may have met the bot check meanwhile)
            raise YTBlocked(BOT_TEXT)
        try:
            out = fn(*a, **k)
        except Exception as e:  # noqa: BLE001
            from app.ingest import is_bot_block

            if is_bot_block(e):
                YT_GATE["blocked"]()
                raise YTBlocked(BOT_TEXT) from e
            raise
    YT_GATE["fine"]()
    return out


# ---------------------------------------------------------------- the finished dish on screen (worker/dish_look.py)
SCAN_STEP = 2.0  # one frame every 2 s of a whole licensed video
RUN_CAP = 16.0  # seconds taken from one stretch of the dish at most (more stretches = more variety)


def _rgb_frames(path: pathlib.Path, ffmpeg: str, step: float, box: str = ""):
    """Small RGB frames (72x128) every step seconds, black bars cropped: what dish_look scores."""
    import numpy as np

    r = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-vf", f"{box}fps=1/{step},scale=72:128", "-f", "rawvideo",
                        "-pix_fmt", "rgb24", "-"], capture_output=True, timeout=1800, **HIDE)
    a = np.frombuffer(r.stdout, np.uint8)
    n = a.size // (128 * 72 * 3)
    return a[: n * 128 * 72 * 3].reshape(n, 128, 72, 3)


def dish_refs(dish: str, proj: pathlib.Path, log, n: int = 6) -> tuple[list[dict], dict | None]:
    """Up to n free-licence Commons photos whose TITLE names the dish (nearly always the finished dish): the reference
    look for dish_look, and the best one can open the film when no footage shows the dish. Best match first."""
    import numpy as np
    from PIL import Image

    import dish_look as dl
    from app import film_plan as fp

    if not dish:
        return [], None
    must = [dish.split()[0]] + [k for k, v in fp.HI_DISH.items() if v == dish]
    rdir = proj / "assets" / "dishref"
    rdir.mkdir(parents=True, exist_ok=True)
    refs, seen = [], set()
    for q in (dish, f"{dish} food"):
        if len(refs) >= n:
            break
        try:
            pool = search_commons(q)
        except Exception as e:  # noqa: BLE001
            log(f"film: Commons search '{q}' failed ({str(e)[:80]})")
            continue
        for d in pool:
            t = d.get("title") or ""
            if len(refs) >= n or t in seen or not any(m.lower() in t.lower() for m in must):
                continue
            seen.add(t)
            f = rdir / f"D{len(refs)}.jpg"
            try:
                _download(d["thumb"] or d["url"], f)
            except Exception:  # noqa: BLE001
                continue
            refs.append({"id": f"D{len(refs)}", "kind": "photo", "look": "dish", "path": str(f), "file": f.name,
                         "what": t[5:].rsplit(".", 1)[0][:80], "credit": (d.get("credit") or "unknown author")[:160],
                         "license": d.get("license") or "", "license_url": d.get("license_url") or "", "source": d.get("source") or ""})
    arrays = []
    for r in refs:
        try:
            arrays.append(np.asarray(Image.open(r["path"]).convert("RGB").resize((96, 96))))
        except Exception:  # noqa: BLE001
            arrays.append(None)
    prof = dl.profile([a for a in arrays if a is not None])
    for r, a in zip(refs, arrays):
        r["score"] = dl.score(a, prof) if a is not None else 0.0
    refs = sorted([r for r, a in zip(refs, arrays) if a is not None], key=lambda r: -r["score"])
    return refs, prof


def download_scan(video_id: str, out_dir: pathlib.Path) -> pathlib.Path:
    """The whole video at the smallest size (144p, ~20 MB for 27 min, no sound): only to look through it."""
    import yt_dlp

    from app.ingest import _opts

    out_dir.mkdir(parents=True, exist_ok=True)
    have = list(out_dir.glob(f"scan_{video_id}.*"))
    if have:
        return have[0]
    with yt_dlp.YoutubeDL(_opts({"format": "160/worstvideo[height<=360]/worst", "outtmpl": str(out_dir / f"scan_{video_id}.%(ext)s"),
                                 "max_filesize": 150 * 1024 * 1024})) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
    return pathlib.Path(info["requested_downloads"][0]["filepath"])


def scan_runs(path: pathlib.Path, ffmpeg: str, prof: dict | None, step: float = SCAN_STEP, min_run: int = 3) -> list[dict]:
    """The stretches of a video that show the finished dish (dish_look.runs: best first)."""
    import dish_look as dl

    if not prof:
        return []
    fr = _rgb_frames(path, ffmpeg, step, picture_box(path, ffmpeg, _duration(path, ffmpeg)))
    return dl.runs([dl.score(f, prof) for f in fr], step, min_run)


def est_seconds(script: dict) -> float:
    """The film's length before the voice exists (the story card's estimate)."""
    lines = script.get("lines") or []
    words = sum(len(str(x.get("text", "")).split()) for x in lines)
    return round(words / 2.5 + 0.32 * len(lines) + 2.7, 1)


def scout_footage(script: dict, job: dict, proj: pathlib.Path, ffmpeg: str, log, prog, est_total: float) -> dict:
    """Find footage that SHOWS the finished dish before anything else is made: the reference photos, the whole of the
    channel's own licensed videos about the dish looked through (a frame every 2 s), the best stretches downloaded at
    full size; the clip windows and Commons videos as before, their dish stretches split out. -> {"sources" (videos,
    look "dish"/"other"), "hook" (the best dish photo), "dish_s", "check" (film_plan.dish_enough + "note"), "dish"}."""
    from app import film_plan as fp
    from app.ingest import download_section

    dish = fp.dish_of(script.get("topic") or job.get("topic", "")) or job.get("dish") or ""
    prog("looking for footage of the finished dish")
    refs, prof = dish_refs(dish, proj, log)
    fdir = proj / "footage"
    found = []
    for ref in ([x for x in job.get("footage") or [] if x.get("scan")][:2] if prof else []):  # nothing to judge by: no scan
        prog(f"looking through {str(ref.get('what') or ref['video_id'])[:40]} for the dish")
        try:
            rr = scan_runs(_yt(download_scan, ref["video_id"], fdir / "scan"), ffmpeg, prof)
            found += [{**r, "ref": ref} for r in rr]
            log(f"film: {ref['video_id']}: {len(rr)} stretches show the dish ({sum(r['end'] - r['start'] for r in rr):.0f} s)")
        except YTBlocked:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"film: {ref.get('video_id')} not looked through ({str(e)[:100]})")
    found.sort(key=lambda r: -((r["end"] - r["start"]) * r["score"]))
    chosen, tot = [], 0.0
    for r in found:
        if tot >= max(12.0, est_total) or len(chosen) >= 6:
            break
        a = r["start"] + 0.5
        b = min(r["end"] - 0.5, a + RUN_CAP)
        if b - a >= 3.0:
            chosen.append((r, a, b))
            tot += b - a
    sources, dish_s = [], 0.0
    for i, (r, a, b) in enumerate(chosen):
        prog(f"downloading the dish footage {i + 1} of {len(chosen)}")
        ref = r["ref"]
        try:
            p = _yt(download_section, ref["video_id"], a, b, fdir / f"dish{i}")
            d = _duration(p, ffmpeg)
        except YTBlocked:
            raise
        except Exception as e:  # noqa: BLE001
            log(f"film: dish footage {ref['video_id']} {a:.0f}-{b:.0f} s not downloaded ({str(e)[:100]})")
            continue
        if d >= 2.0:
            sources.append({"id": f"dish{i}", "kind": "video", "look": "dish", "score": r["score"], "run_s": r["end"] - r["start"], "path": str(p),
                            "dur": max(0.0, d - 0.6), "skip": 0.3, "box": picture_box(p, ffmpeg, d), "dish_match": True,
                            "own_clip": True, "credit": ref.get("credit", ""), "license": ref.get("license", ""),
                            "source": ref.get("source", ""), "what": ref.get("what", ""), "at": [round(a, 1), round(b, 1)]})
            dish_s += max(0.0, d - 0.6)
    other = gather_footage(script, {**job, "footage": [x for x in job.get("footage") or [] if not x.get("scan")]}, proj, ffmpeg, log, prog)
    for src in other:
        src["look"] = "other"
        if not (prof and src.get("dish_match")):
            continue  # another dish's video: golden pakoras must never pass for samosas
        try:
            rr = scan_runs(pathlib.Path(src["path"]), ffmpeg, prof, step=1.0, min_run=5)  # 5 s in a row, like the scans' 6 s
        except Exception:  # noqa: BLE001
            rr = []
        for k, r in enumerate(rr[:3]):
            dur = r["end"] - r["start"] - 0.5
            if dur >= 2.0:
                sources.append({**src, "id": f"{src['id']}d{k}", "look": "dish", "score": r["score"], "run_s": r["end"] - r["start"], "dur": round(dur, 2),
                                "skip": float(src.get("skip") or 0) + r["start"] + 0.25})
                dish_s += dur
    sources += other
    check = fp.dish_enough(dish_s, est_total, hook_photo=bool(refs))
    check["note"] = "" if check["ok"] else fp.no_footage_note(dish, check)
    log(f"film: the finished {dish or 'dish'}: {dish_s:.0f} s of footage, {len(refs)} reference photos -> "
        + ("enough" if check["ok"] else check["note"]))
    return {"sources": sources, "hook": refs[:1], "refs": refs, "dish_s": round(dish_s, 1), "check": check, "dish": dish}


def _download_big(url: str, dest: pathlib.Path):
    import httpx
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    if not (url.startswith("https://") and host.endswith(".wikimedia.org")):
        raise RuntimeError(f"refused to download from {host}")
    fc = _commons()
    with httpx.stream("GET", url, headers={"User-Agent": fc.UA}, timeout=300, follow_redirects=False) as r:
        r.raise_for_status()
        size = 0
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes(1 << 16):
                size += len(chunk)
                if size > MAX_VIDEO:
                    raise RuntimeError("video too large")
                f.write(chunk)


def build_base(shots: list[dict], sources: dict, size: str, proj: pathlib.Path, ffmpeg: str, prog) -> pathlib.Path:
    """The picture: one short shot after another (a cut every 2-3 s), each the real footage cover-cropped to the frame
    with a slow pan (photos: a slow push-in), joined without encoding again. No fade to black anywhere."""
    W, H = map(int, size.split("x"))
    sdir = proj / "out" / "shots"
    sdir.mkdir(parents=True, exist_ok=True)
    files = []
    for k, sh in enumerate(shots):
        if k % 4 == 0:
            prog(f"cutting the footage ({k + 1} of {len(shots)} shots)")
        src = sources.get(sh["src"])
        d = sh["dur"]
        out = sdir / f"s{k:03d}.mp4"
        left = k % 2 == 0
        pan = f"x='(iw-ow)*min(1,t/{d:.3f})'" if left else f"x='(iw-ow)*(1-min(1,t/{d:.3f}))'"
        if src is None or src["kind"] == "none":
            cmd = [ffmpeg, "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=0x1a1410:s={W}x{H}:r=30", "-t", f"{d:.3f}"]
            vf = "format=yuv420p"
        elif src["kind"] == "photo" and sh.get("push"):  # the finished dish opens the film: a slow push-in, dish large
            nf = max(1, int(round(d * 30)))
            cmd = [ffmpeg, "-y", "-v", "error", "-loop", "1", "-framerate", "30", "-t", f"{d:.3f}", "-i", src["path"]]
            vf = (f"scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,crop={W * 2}:{H * 2},"
                  f"zoompan=z='1.04+0.12*on/{nf}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps=30")
        elif src["kind"] == "photo":
            cmd = [ffmpeg, "-y", "-v", "error", "-loop", "1", "-t", f"{d:.3f}", "-i", src["path"]]
            vf = f"scale={int(W * 1.12)}:{int(H * 1.12)}:force_original_aspect_ratio=increase,crop={W}:{H}:{pan}:y='(ih-oh)/2'"
        else:
            start = float(src.get("skip") or 0) + float(sh["start"])
            loop = ["-stream_loop", "-1"] if sh.get("loop") else []
            cmd = [ffmpeg, "-y", "-v", "error", *loop, "-ss", f"{start:.3f}", "-t", f"{d:.3f}", "-i", src["path"]]
            vf = (src.get("box") or "") +                 f"scale={int(W * 1.08)}:{int(H * 1.08)}:force_original_aspect_ratio=increase,crop={W}:{H}:{pan}:y='(ih-oh)/2'"
        cmd += ["-an", "-vf", vf + ",setsar=1,fps=30,format=yuv420p", "-t", f"{d:.3f}", "-c:v", "libx264", "-preset", "veryfast",
                "-crf", "19", "-g", "30", "-r", "30", str(out)]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600, **HIDE)
        if r.returncode != 0 or not out.exists():
            raise RuntimeError("a shot could not be cut: " + (r.stderr or "")[-300:])
        files.append(out)
    lst = sdir / "list.txt"
    lst.write_text("".join(f"file '{f.resolve().as_posix()}'\n" for f in files), encoding="utf-8")
    base = proj / "out" / "base.mp4"
    subprocess.run([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(base)],
                   check=True, capture_output=True, **HIDE)
    return base


def dish_weight(src: dict) -> float:
    """How sure the dish is in this source: its look score x how long the stretch ran (10 s and more = sure)."""
    return float(src.get("score") or 0.5) * min(1.0, float(src.get("run_s") or 10.0) / 10.0)


def thumb_candidates(shots: list[dict], sources: dict, proj: pathlib.Path, ffmpeg: str, n: int = 3,
                     dish_photos: list | None = None) -> list[dict]:
    """Up to three sharp, colourful frames that SHOW THE FINISHED DISH (shots marked look "dish": full resolution, from
    the footage itself, never a title card or a preparation shot); the dish's own photos when the footage has fewer.
    The thumbnail's picture choices (none at all rather than flour)."""
    import numpy as np
    from PIL import Image, ImageFilter

    tdir = proj / "out" / "thumbs"
    tdir.mkdir(parents=True, exist_ok=True)
    scored, seen = [], set()
    for k, sh in enumerate(shots):
        src = sources.get(sh["src"])
        if src is None or src["kind"] == "none" or (src["id"], int(sh["start"] // 4)) in seen or sh.get("look", "dish") != "dish":
            continue
        seen.add((src["id"], int(sh["start"] // 4)))
        p = tdir / f"cand{k:03d}.jpg"
        if src["kind"] == "photo":
            Image.open(src["path"]).convert("RGB").save(p, quality=92)
        else:
            t = float(src.get("skip") or 0) + float(sh["start"]) + sh["dur"] / 2
            subprocess.run([ffmpeg, "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", src["path"], "-frames:v", "1", "-q:v", "2", str(p)],
                           capture_output=True, **HIDE)
        if not p.exists():
            continue
        im = Image.open(p).convert("RGB")
        g = np.asarray(im.convert("L").resize((320, int(320 * im.height / max(1, im.width)))), np.float32)
        sharp = float(np.asarray(Image.fromarray(g.astype(np.uint8)).filter(ImageFilter.FIND_EDGES), np.float32).var())
        score = sharp * (1.0 + _colourful(p) / 60.0) * (1.4 if src["kind"] == "video" else 1.0) * (1.2 if src.get("dish_match") else 1.0)
        if src.get("look") == "dish":  # a long stretch of the dish is surer than a short look-alike (golden sweet potatoes)
            score *= dish_weight(src) ** 2
        scored.append((score, src["id"], p, src))
    for k, ph in enumerate(dish_photos or []):  # the dish's photos only fill up (a real frame first)
        if ph["id"] in {x[1] for x in scored}:
            continue
        p = tdir / f"dishref{k}.jpg"
        try:
            Image.open(ph["path"]).convert("RGB").save(p, quality=92)
        except Exception:  # noqa: BLE001
            continue
        scored.append((-1.0 - k, ph["id"], p, ph))
    scored.sort(key=lambda x: -x[0])
    out, used = [], set()
    for score, sid, p, src in scored:
        if sid in used and len({x[1] for x in scored}) > len(used):
            continue
        used.add(sid)
        q = tdir / f"t{len(out)}.jpg"
        im = Image.open(p).convert("RGB")
        im.thumbnail((1920, 1920))
        im.save(q, quality=90)
        out.append({"file": q, "id": sid, "source": src.get("source", ""), "credit": src.get("credit", ""), "kind": src["kind"]})
        if len(out) >= n:
            break
    return out


def make_footage(job: dict, work: pathlib.Path, ffmpeg: str, llm: tuple, log, prog) -> dict:
    """A story film over real footage: script -> voice (one take per line) -> footage (own licensed clips, Commons
    videos; photos only for gaps) -> shots (a cut every 2-3 s) -> overlay (hook, words, map, captions, payoff card) ->
    sound -> one encode. The "interesting to watch" check runs on the plan before anything is rendered."""
    from app import film_plan as fp

    t_start, times = time.time(), {}
    fmt = job.get("format") or "short"
    size = "x".join(map(str, fp.FORMATS[fmt]["size"]))
    rsize = render_size(fmt)
    lang = job.get("lang") or "en"
    voice = job.get("voice") or fp.VOICES.get(lang, fp.VOICES["en"])
    headers = job.get("_headers") or {}
    if voice.startswith("omni:") and not (owner_token(headers) and voice[5:] in omni_available()):
        log("film: the saved voices are only for the owner's own channel on this PC: using the standard voice")
        voice = fp.VOICES.get(lang, fp.VOICES["en"])  # (the server never asks a customer's helper for them)
    env = {**os.environ, "PATH": str(ffmpeg_dir(ffmpeg)) + os.pathsep + os.environ.get("PATH", ""), "PYTHONUTF8": "1"}
    owner = isinstance(job.get("script"), dict) and job["script"].get("lines")
    proj = work / "film"
    shutil.rmtree(proj, ignore_errors=True)
    proj.mkdir(parents=True)
    watch, script = [], None
    for attempt in range(1 if owner else 2):
        if owner:
            script = fp.annotate({**job["script"], "topic": job["script"].get("topic") or job.get("topic", "")})
        else:
            prog("writing the story")
            t = time.time()
            script = write_script(job, llm[0], llm[1], llm[2], log, avoid_ai=attempt > 0)
            times["script_s"] = round(time.time() - t, 1)
        script = fp.ensure_loop(script)
        watch = fp.watch_check(script)
        if all(r["ok"] for r in watch):
            break
        log("film: watch check: " + "; ".join(r["rule"] for r in watch if not r["ok"]) + (" - new script" if not owner else ""))
    # the dish first: footage that shows the finished dish is found BEFORE the voice (an owner's voice costs an hour)
    t = time.time()
    scout = scout_footage(script, job, proj, ffmpeg, log, prog, est_seconds(script))
    times["footage_s"] = round(time.time() - t, 1)
    if not scout["check"]["ok"] and not job.get("dish_ok"):
        raise RuntimeError(scout["check"]["note"])  # never a film of something else (the card suggests the next topic)
    prog("making the voice")
    t = time.time()
    timing, voice = voice_or_standard(script, voice, proj, ffmpeg, log, job, times)
    times["voice_s"] = round(time.time() - t, 1)
    t = time.time()
    sources_l = scout["sources"]
    prog("finding photos for the gaps")
    photos, has_map = gather_photos(script, proj, {**job, "frames": []}, job.get("_server", ""), headers, log)
    photo_src = [{"id": p["id"], "kind": "photo", "path": str(proj / "assets" / "photos" / p["file"]), "dur": 999, **p}
                 for p in photos if p["id"] != "MAP"]
    photo_src += [{**h, "dur": 999} for h in scout["hook"]]  # the finished dish's photo: only ever the opening shot
    times["photos_s"] = round(time.time() - t, 1)
    shots = fp.assign_footage(timing, sources_l + photo_src, max_shot=2.6)
    sources = {s["id"]: s for s in sources_l + photo_src}
    total = timing["total_duration"]
    share = fp.dish_share(shots)
    first = shots[0]["look"] if shots else "other"
    dish_info = {"ok": share >= fp.DISH_FLOOR and first == "dish", "share": share, "have": round(share * total, 1),
                 "need": round(fp.DISH_FLOOR * total, 1), "dish_s": scout["dish_s"],
                 "first": ("video" if shots[0]["kind"] == "video" else "photo") if first == "dish" else None}
    if not dish_info["ok"] and not job.get("dish_ok"):
        raise RuntimeError(fp.no_footage_note(scout["dish"], dish_info))
    plan = fp.footage_plan(script, timing, fmt, has_map=has_map)
    cuts = [sum(x["dur"] for x in shots[:i]) for i in range(1, len(shots))] + [it["t_in"] for it in plan["items"]]
    watch = fp.watch_check(script, timing, cuts, fade_out=0.0)
    watch.append({"rule": "the finished dish opens the film", "ok": first == "dish",
                  "why": {"video": "footage of the dish", "photo": "a photo of the dish, pushing in"}.get(dish_info["first"] or "",
                                                                                                         "no shot of the dish first")})
    watch.append({"rule": f"the dish is on screen at least {int(fp.DISH_FLOOR * 100)}% of the film", "ok": share >= fp.DISH_FLOOR,
                  "why": f"{share * 100:.0f}% ({dish_info['have']:.0f} s of {total:.0f} s)"})
    (proj / "overlay.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    t = time.time()
    base = build_base(shots, sources, rsize, proj, ffmpeg, prog)
    times["shots_s"] = round(time.time() - t, 1)
    # sound: the plan's cues (a whoosh on every cut of a line, the words landing) + the voice
    cues = [{"type": c["kind"], "t": c["t"], "gain": c.get("gain", 0.5), **({"dur": c["dur"]} if "dur" in c else {})} for c in plan["cues"]]
    (proj / "sfx_cues.json").write_text(json.dumps({"duration": timing["total_duration"], "cues": cues, "room_tone": []}), encoding="utf-8")
    prog("sound effects and mix")
    t = time.time()
    _run([sys.executable, str(SCRIPTS / "build_sfx.py"), "--project", str(proj)], 900, env)
    _run([sys.executable, str(SCRIPTS / "mix_soundtrack.py"), "--project", str(proj), "--lufs", "-14", "--sfx-db", "-10",
          "--fade-out", "0.01"], 900, env)
    times["sound_s"] = round(time.time() - t, 1)
    out = proj / "out" / "film.mp4"
    prog("rendering on the PC 0%", 0)
    t = time.time()
    render_with_progress([sys.executable, str(RENDER), "--project", str(proj), "--ffmpeg", ffmpeg, "--footage", str(base),
                          "--plan", str(proj / "overlay.json"), "--size", size, "--render-size", rsize, "--out", str(out),
                          "--audio", "audio/mix.m4a"], proj, int(timing["total_duration"] * 30), prog, 6 * 3600)
    times["render_s"] = round(time.time() - t, 1)
    chk = []
    for k, tt in enumerate((0.0, 1.0, max(0.0, timing["total_duration"] / 2), timing["total_duration"] - 0.2)):
        p = proj / "out" / f"final_{k}.png"
        subprocess.run([ffmpeg, "-y", "-v", "error", "-ss", f"{tt:.2f}", "-i", str(out), "-frames:v", "1", str(p)], capture_output=True, **HIDE)
        if p.exists():
            chk.append(p)
    change, black = frame_checks(chk[:3]) if len(chk) >= 2 else (None, None)
    watch.append({"rule": "the first second moves", "ok": change is None or change >= 4.0, "why": f"change {change or 0:.1f}"})
    if black and black > 0.5:
        raise RuntimeError("the finished film is mostly black")
    thumbs = thumb_candidates(shots, sources, proj, ffmpeg, dish_photos=scout["refs"][:3])
    used, credited = [], set()
    for sid in list(dict.fromkeys(s["src"] for s in shots)) + [t.get("id") for t in thumbs if t.get("kind") == "photo"]:
        s = sources.get(sid) or next((r for r in scout["refs"] if r["id"] == sid), None)
        if s is None or (s.get("credit", ""), s.get("source", "")) in credited:
            continue  # one credit line per source (the dish stretches of one video share its credit)
        credited.add((s.get("credit", ""), s.get("source", "")))
        used.append({"id": sid, "what": s.get("what") or s.get("title", ""), "credit": s.get("credit", ""), "license": s.get("license", ""),
                     "license_url": s.get("license_url", ""), "source": s.get("source", ""), "own_clip": bool(s.get("own_clip")),
                     "kind": s["kind"]})
    if has_map and any(it["kind"] == "map" for it in plan["items"]):
        used += [p for p in photos if p["id"] == "MAP"]
    secs = {"own": 0.0, "commons": 0.0, "photo": 0.0}
    for s in shots:
        src = sources.get(s["src"]) or {}
        secs["own" if src.get("own_clip") else "commons" if src.get("kind") == "video" else "photo"] += s["dur"]
    (proj / "credits.md").write_text(fp.credits_md(used, voice), encoding="utf-8")
    story = fp.story_export(script, timing, fmt, prompts=True)
    meta = {"script": script, "timing": {"total_duration": timing["total_duration"], "segments": timing["segments"]},
            "photos": used, "credits_md": fp.credits_md(used, voice), "voice": voice, "render_s": times.get("render_s"),
            "total_s": round(time.time() - t_start, 1), "times": times, "watch": watch, "style": "footage",
            "structure": script.get("structure"), "story": story["story"], "size": size, "render_size": rsize,
            "footage_s": {k: round(v, 1) for k, v in secs.items()}, "shots": len(shots), "dish": dish_info,
            "shot_list": [{k: x.get(k) for k in ("src", "dur", "look", "kind", "push")} for x in shots]}
    log(f"film: made in {meta['total_s']:.0f}s ({times}); footage own {secs['own']:.0f}s, Commons {secs['commons']:.0f}s, "
        f"photos {secs['photo']:.0f}s; the dish on screen {share * 100:.0f}%, opening: {dish_info['first']}")
    return {"video": out, "meta": meta, "project": proj, "thumbs": thumbs}


def write_story(job: dict, work: pathlib.Path, llm: tuple, log, prog=None, ffmpeg: str | None = None) -> dict:
    """The story stage: the script, up to 3 free photo choices per line (small previews), a voice sample of the first
    lines. Returns {"meta", "pics": {name: bytes}}."""
    from app import film_plan as fp

    prog = prog or (lambda stage, pct=None: None)
    prog("writing the story")
    script = fp.ensure_loop(write_script(job, llm[0], llm[1], llm[2], log))
    if not all(r["ok"] for r in fp.watch_check(script)):  # not interesting enough to watch: one new script
        script = fp.ensure_loop(write_script(job, llm[0], llm[1], llm[2], log, avoid_ai=script.get("source") == "ai"))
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
    dish_look = None
    if ffmpeg and job.get("style", "footage") == "footage":  # what the footage shows of the finished dish: in the review
        try:
            sc = scout_footage(script, job, work / "scout", ffmpeg, log, prog, est_seconds(script))
            dish_look = {**sc["check"], "dish_s": sc["dish_s"]}
        except YTBlocked:
            raise  # the story waits with every other download (the server gives the try back)
        except Exception as e:  # noqa: BLE001
            log(f"film: the footage was not looked through ({str(e)[:100]})")
        finally:
            shutil.rmtree(work / "scout", ignore_errors=True)
    prog("making a voice sample")
    try:
        sample = " ".join(x["text"] for x in script["lines"][:2])
        asyncio.run(_say(sample, job.get("voice") or fp.VOICES.get(job.get("lang") or "en", fp.VOICES["en"]), str(work / "voice.mp3"), "-3%"))
        pics["voice.mp3"] = (work / "voice.mp3").read_bytes()
    except Exception as e:  # noqa: BLE001
        log(f"film: voice sample skipped ({str(e)[:80]})")
    return {"meta": {"script": script, "candidates": cands, "choice": choice, "watch": fp.watch_check(script),
                     "dish_look": dish_look}, "pics": pics}


def run(job: dict, server: str, headers: dict, ffmpeg: str, llm: tuple, data_dir: pathlib.Path, log, post, tell_failed):
    """The helper's film job: the story (POST /api/worker/film-story/<clip>) or the video (POST /api/worker/film/<clip>),
    or tell the server why not. Progress goes to the card on the way."""
    import httpx

    cid = job["clip_id"]
    work = data_dir / "films" / f"c{cid}-{int(time.time())}"
    BLOCKED["words"] = str(job.get("blocked") or "")[:2000]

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
            res = write_story({**job, "_server": server, "_headers": headers}, work, llm, log, prog, ffmpeg=ffmpeg)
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
        meta["thumbs"] = [{k: v for k, v in x.items() if k != "file"} for x in res.get("thumbs") or []]
        files = [("file", ("film.mp4", res["video"].read_bytes(), "video/mp4"))]
        files += [("thumbs", (f"t{i}.jpg", x["file"].read_bytes(), "image/jpeg")) for i, x in enumerate(res.get("thumbs") or [])]
        r = None
        for i in range(3):
            try:
                r = httpx.post(f"{server}/api/worker/film/{cid}", headers=headers, timeout=1800, files=files,
                               data={"meta": json.dumps(meta, ensure_ascii=False)})
                if r.status_code < 500:
                    break
            except httpx.TransportError:
                if i == 2:
                    raise
            time.sleep(15 * (i + 1))
        if r is not None and r.status_code >= 400:
            raise RuntimeError(f"the server refused the film ({r.status_code}): {r.text[:200]}")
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
