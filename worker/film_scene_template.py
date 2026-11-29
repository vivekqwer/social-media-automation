"""Scene of a Raji Studio cinematic food film, written into the film's project folder as scene.py.

It follows the cinematic-skill template (vendor/cinematic_film/assets/template/scene.py): lay the world out in
clusters, add items on voiceover times, then camera keys with film.shot(). Here no person writes it by hand: the
layout and the times come from scene_plan.json, made by app/film_plan.py from the script, the narration timing and the
photo sizes. Only the item types below can be made (the plan is data, never code).
"""
import json

from engine import BigText, Counter, Film, MapPin, PenMark, Print, Stamp, StringLine

ALLOWED = {"Print": Print, "BigText": BigText, "Stamp": Stamp, "StringLine": StringLine, "MapPin": MapPin,
           "Counter": Counter, "PenMark": PenMark}
TUPLES = ("a", "b", "rgb", "bar")


def build_film(doc):
    plan = json.loads((doc.dir / "scene_plan.json").read_text(encoding="utf-8"))
    film = Film(doc.duration, fps=int(plan.get("fps", 30)), look=plan.get("look", "wall"))
    film.fade_in, film.fade_out = float(plan.get("fade_in", 0.0)), float(plan.get("fade_out", 1.0))
    for it in plan["items"]:
        cls = ALLOWED[it["cls"]]
        args = {k: (tuple(v) if k in TUPLES and isinstance(v, list) else v) for k, v in it["args"].items()}
        film.add(cls(**args))
    for t, x, y, z, rot, radius, strength in plan["shots"]:
        film.shot(float(t), float(x), float(y), float(z), rot=float(rot), radius=float(radius), strength=float(strength))
    for c in plan.get("cues", []):
        film.cue(c["kind"], float(c["t"]), float(c.get("gain", 1.0)), **({"dur": float(c["dur"])} if "dur" in c else {}))
    film.room_tone = plan.get("room_tone", [])
    return film
