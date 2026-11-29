# Vendored: cinematic-skill (cinematic-film)

- Source: https://github.com/Moh4696/cinematic-skill
- Commit: bf435561c6203f90f971300efe952b68b5ec3417
- Licence: MIT (see LICENSE in this folder, copyright (c) 2026 exploraX)
- Used by Raji Studio's "Cinematic food films" (app/films.py, app/film_plan.py, worker/film_maker.py, worker/film_render.py).

## What is here (unchanged copies of the upstream files)

- `scripts/engine.py` - the film engine (Skia): camera, spotlight, items, looks, film finish
- `scripts/captions.py` - caption styles (the helper subclasses it for a 9:16 layout)
- `scripts/build_sfx.py` - synthesised sound effects (no samples, nothing to license)
- `scripts/mix_soundtrack.py` - voice + effects mix, two-pass loudness normalisation
- `scripts/prep_assets.py` - photo grading and generated board textures
- `scripts/fetch_commons.py` - Wikimedia Commons search with licence check (the helper imports `api`, `info`,
  `FREE`, `IIPROP` and downloads with its own size-capped function that only accepts *.wikimedia.org hosts)
- `scripts/render.py`, `scripts/burn_captions.py` - kept for reference; the helper renders with
  worker/film_render.py (same chunked method, captions composited in the same pass, ffmpeg path passed in)
- `assets/template/` - the starter project the generated scene follows
- `references/` - the skill's notes on film, story, sound, voice, performance and archives; `SKILL.md`

## Left out on purpose

- `install.sh` (installs the skill into coding agents and can clone from the internet)
- `scripts/get_fonts.py` (downloads fonts; the repo's own fonts/ are used: Anton for "cond", Noto Sans for labels)
- `scripts/make_map.py` (downloads map data from a CDN; the India map is a Commons file instead)
- `scripts/tts_say.py`, `split_takes.py`, `build_narration.py`, `make_beats.py`, `check_setup.py`, `new_project.py`
  (agent workflow tools; the helper synthesises one take per line with edge-tts so timing is exact)
- `examples/`, plugin manifests, tests

No file in this folder is run on the server. On the helper PC nothing here makes a network call except
`fetch_commons.api` (commons.wikimedia.org API).
