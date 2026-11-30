"""Narrate a film's lines with OmniVoice in one of the owner's saved voices: one model load, one take per line (so the
per-line timing stays exact). Run ONLY with the OmniVoice venv (D:\\voicestudio\\.venv), as a subprocess of
worker/film_maker.py, and only for the owner's own channel: the OmniVoice weights are CC-BY-NC (non-commercial).
film_maker never calls this for a customer's account, and nothing of D:\\voicestudio is in this repository or the
helper's update ZIP.

  python omni_lines.py --studio D:\\voicestudio --voice male_deep --lines lines.json --out DIR [--speed 1.0]

lines.json: ["line one", "line two", ...]  ->  DIR/seg01.wav, seg02.wav, ... (24 kHz mono) and DIR/omni.json
"""
import argparse
import json
import os
import pathlib
import sys
import time


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--studio", required=True)
    ap.add_argument("--voice", required=True)
    ap.add_argument("--lines", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--speed", type=float, default=1.0)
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
