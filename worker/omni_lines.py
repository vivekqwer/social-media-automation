"""Narrate a film's lines with OmniVoice in one of the owner's saved voices: one model load, one take per line (so the
per-line timing stays exact). Run ONLY with the OmniVoice venv (D:\\voicestudio\\.venv), as a subprocess of
worker/film_maker.py, and only for the owner's own channel: the OmniVoice weights are CC-BY-NC (non-commercial).
film_maker never calls this for a customer's account, and nothing of D:\\voicestudio is in this repository or the
helper's update ZIP.

  python omni_lines.py --studio D:\\voicestudio --voice male_deep --lines lines.json --out DIR [--speed 1.0]

lines.json: ["line one", "line two", ...]  ->  DIR/seg01.wav, seg02.wav, ... (24 kHz mono) and DIR/omni.json

--one-take: the whole text in one take (much faster than one take per line: each generate call has a large fixed
cost on a 2-core PC), then cut at the pauses nearest to where each line should end (by its share of the letters), so
every line still gets its own file and the film's timing stays on the words.
"""
import argparse
import json
import os
import pathlib
import sys
import time


def split_take(x, sr: int, lines: list[str]):
    """Cut one narration into its lines: at the silences nearest to each line's expected end (letters share)."""
    import re

    import numpy as np

    x = np.asarray(x, dtype=np.float32)
    hop = int(sr * 0.02)
    env = np.array([np.sqrt(np.mean(x[i:i + hop] ** 2)) for i in range(0, max(1, len(x) - hop), hop)]) if len(x) > hop else np.zeros(1)
    thr = max(0.015 * float(env.max() or 1.0), float(np.percentile(env, 20)) * 1.5)
    quiet = env < thr
    voiced = np.where(~quiet)[0]
    a0, a1 = (voiced[0], voiced[-1]) if voiced.size else (0, len(env) - 1)
    runs, k = [], a0
    while k <= a1:
        if quiet[k]:
            j = k
            while j <= a1 and quiet[j]:
                j += 1
            if (j - k) * 0.02 >= 0.14:
                runs.append(((k + j) / 2 * 0.02, (j - k) * 0.02))
            k = j
        else:
            k += 1
    letters = [max(1, len(re.findall(r"\w", s))) for s in lines]
    tot, acc, cuts, used = sum(letters), 0, [], set()
    t0, t1 = a0 * 0.02, a1 * 0.02
    for n in letters[:-1]:
        acc += n
        want = t0 + (t1 - t0) * acc / tot
        best = None
        for idx, (c, ln) in enumerate(runs):
            if idx in used or (cuts and c <= cuts[-1] + 0.3):
                continue
            score = abs(c - want) - 0.4 * min(ln, 0.8)  # a longer pause is a likelier sentence end
            if best is None or score < best[0]:
                best = (score, idx, c)
        if best is not None and abs(best[2] - want) < 2.0:
            used.add(best[1])
            cuts.append(best[2])
        else:
            cuts.append(max(want, (cuts[-1] + 0.3) if cuts else want))
    edges = [0.0] + cuts + [len(x) / sr]
    return [x[int(a * sr):int(b * sr)] for a, b in zip(edges, edges[1:])]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--studio", required=True)
    ap.add_argument("--voice", required=True)
    ap.add_argument("--lines", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--one-take", action="store_true")
    a = ap.parse_args()
    studio = pathlib.Path(a.studio)
    os.environ.setdefault("HF_HOME", r"D:\DevCache\huggingface")
    import soundfile as sf
    import torch
    from omnivoice import OmniVoice

    vdir = studio / "voices"
    meta = json.loads((vdir / "voices.json").read_text(encoding="utf-8"))
    if a.voice not in meta:
        sys.exit(f"no such voice: {a.voice}")
    lines = json.loads(pathlib.Path(a.lines).read_text(encoding="utf-8"))
    out = pathlib.Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(os.cpu_count() or 2)
    t0 = time.time()
    model = OmniVoice.from_pretrained("k2-fsa/OmniVoice", device_map="cpu", dtype=torch.float32)
    prompt = model.create_voice_clone_prompt(ref_audio=str(vdir / meta[a.voice]["file"]), ref_text=meta[a.voice]["ref_text"])
    load_s = time.time() - t0
    times = []
    if a.one_take:
        t = time.time()
        audio = model.generate(text=" ".join(lines), voice_clone_prompt=prompt, speed=a.speed)
        x = audio[0] if isinstance(audio, (list, tuple)) else audio
        x = x.squeeze().cpu().numpy() if hasattr(x, "cpu") else x
        sf.write(str(out / "take.wav"), x, 24000)
        for i, part in enumerate(split_take(x, 24000, lines), 1):
            sf.write(str(out / f"seg{i:02d}.wav"), part, 24000)
        times = [round(time.time() - t, 1)]
        print(f"one take of {len(lines)} lines: {times[0]} s", flush=True)
        lines = []
    for i, text in enumerate(lines, 1):
        t = time.time()
        audio = model.generate(text=text, voice_clone_prompt=prompt, speed=a.speed)
        x = audio[0] if isinstance(audio, (list, tuple)) else audio
        x = x.squeeze().cpu().numpy() if hasattr(x, "cpu") else x
        sf.write(str(out / f"seg{i:02d}.wav"), x, 24000)
        times.append(round(time.time() - t, 1))
        print(f"line {i}/{len(lines)}: {times[-1]} s", flush=True)
    (out / "omni.json").write_text(json.dumps({"voice": a.voice, "load_s": round(load_s, 1), "line_s": times,
                                               "total_s": round(time.time() - t0, 1)}), encoding="utf-8")
    print("ok", round(time.time() - t0), "s", flush=True)


if __name__ == "__main__":
    main()
