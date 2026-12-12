"""Instagram Reel caption: hook line, one CTA line, optional credit, then 8-12 hashtags in one line.

Pure functions: no network, no DB, no imports from the rest of the app.
"""
import re
import zlib

MAX_CAPTION = 2200
MAX_TAGS = 12
MIN_TAGS = 8

BANNED = {"shorts", "youtubeshorts", "fyp", "foryou", "foryoupage", "follow4follow", "like4like",
          "followforfollow", "l4l", "f4f", "followback", "likeforlike", "instagood", "youtube", "short"}

INDIAN_DISHES = {
    "chole bhature": "cholebhature", "chhole bhature": "cholebhature", "bhature": "cholebhature",
    "paratha": "paratha", "aloo paratha": "alooparatha", "samosa": "samosa", "kachori": "kachori",
    "jalebi": "jalebi", "biryani": "biryani", "dosa": "dosa", "idli": "idli", "vada pav": "vadapav",
    "pani puri": "panipuri", "golgappa": "golgappa", "gol gappe": "golgappa", "momos": "momos",
    "momo": "momos", "kulfi": "kulfi", "chai": "chai", "thali": "thali", "pav bhaji": "pavbhaji",
    "bhel puri": "bhelpuri", "sev puri": "sevpuri", "dahi puri": "dahipuri", "dahi vada": "dahivada",
    "dahi bhalla": "dahibhalla", "aloo tikki": "alootikki", "tikki": "tikki", "chaat": "chaat",
    "papdi chaat": "papdichaat", "raj kachori": "rajkachori", "dhokla": "dhokla", "khandvi": "khandvi",
    "poha": "poha", "upma": "upma", "uttapam": "uttapam", "medu vada": "meduvada", "sambar": "sambar",
    "rasam": "rasam", "pakora": "pakora", "pakoda": "pakora", "bhajiya": "bhajiya", "kebab": "kebab",
    "seekh kebab": "seekhkebab", "tandoori": "tandoori", "butter chicken": "butterchicken",
    "paneer tikka": "paneertikka", "paneer": "paneer", "dal makhani": "dalmakhani", "dal": "dal",
    "rajma chawal": "rajmachawal", "rajma": "rajma", "khichdi": "khichdi", "pulao": "pulao",
    "naan": "naan", "kulcha": "kulcha", "amritsari kulcha": "amritsarikulcha", "puri": "puri",
    "lassi": "lassi", "falooda": "falooda", "rabri": "rabri", "gulab jamun": "gulabjamun",
    "rasmalai": "rasmalai", "rasgulla": "rasgulla", "jalebi rabri": "jalebirabri", "halwa": "halwa",
    "gajar halwa": "gajarhalwa", "ladoo": "ladoo", "barfi": "barfi", "peda": "peda", "kheer": "kheer",
    "malpua": "malpua", "imarti": "imarti", "kathi roll": "kathiroll", "frankie": "frankie",
    "egg roll": "eggroll", "maggi": "maggi", "sandwich": "sandwich", "dabeli": "dabeli",
    "misal pav": "misalpav", "sabudana vada": "sabudanavada", "litti chokha": "littichokha",
    "dal baati": "dalbaati", "kadhi": "kadhi", "haleem": "haleem", "nihari": "nihari",
    "tunday kebab": "tundaykebab", "basket chaat": "basketchaat", "ragda pattice": "ragdapattice",
    "bun maska": "bunmaska", "keema pav": "keemapav", "fish fry": "fishfry", "kulhad": "kulhad",
}

CITIES = ["delhi", "mumbai", "kolkata", "lucknow", "jaipur", "agra", "indore", "amritsar",
          "hyderabad", "chennai", "varanasi", "pune", "ahmedabad", "bangalore", "bengaluru", "surat"]

FOOD_BROAD = ["reels", "viralreels", "streetfood", "explore"]
FOOD_MID = ["indianstreetfood", "desifood", "foodie", "foodreels", "foodlover", "indianfood", "streetfoodindia"]

NICHE_TAGS = {
    "finance": ["reels", "finance", "money", "investing", "personalfinance", "moneytips", "wealth", "stockmarket"],
    "tech": ["reels", "tech", "technology", "gadgets", "techtips", "innovation", "ai", "explore"],
    "fitness": ["reels", "fitness", "workout", "gym", "health", "fitnessmotivation", "exercise", "explore"],
    "general": ["reels", "viralreels", "explore", "trending", "learnontiktok", "didyouknow", "facts", "explore"],
}

FOOD_CTA = [
    "Save this for later 🔖",
    "Send this to someone who loves street food 🤤",
    "Follow{who} for a new desi food Short every day 🍛",
    "Tag your foodie friend who needs to try this 👇",
    "Would you try this? Tell us in the comments 👇",
    "Follow{who} for more easy Indian recipes and street food 🔥",
    "Double tap if your mouth is watering 😋",
    "Share this with your food buddy 🍽️",
]
GENERIC_CTA = [
    "Save this for later 🔖",
    "Send this to someone who needs it 👇",
    "Follow{who} for a new Short every day 🔥",
    "Tell us what you think in the comments 👇",
]

_TAG_OK = re.compile(r"^[a-z0-9]{2,30}$")


def _seed(text: str) -> int:
    return zlib.crc32((text or "").strip().lower().encode("utf-8"))


def clean_title(title: str) -> str:
    t = re.sub(r"#\w+", " ", title or "", flags=re.UNICODE)
    t = re.sub(r"\s+", " ", t).strip()
    return t.strip(" |-–—:,;")


def _norm(text: str) -> str:
    t = re.sub(r"#", " ", (text or "").lower())
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " " + t.strip() + " "


def _find_specific(*texts: str) -> list[str]:
    found: list[str] = []
    for text in texts:
        n = _norm(text)
        hits = []
        for phrase, tag in INDIAN_DISHES.items():
            m = re.search(r" " + re.escape(phrase) + r"(?:s|es)? ", n)
            if m:
                hits.append((m.start(), -len(phrase), tag))
        hits.sort()
        dishes = [t for _, _, t in hits]
        cities = []
        for c in CITIES:
            m = re.search(r" " + c + r" ", n)
            if m:
                cities.append((m.start(), c + "food"))
        cities.sort()
        for t in dishes[:3] + [t for _, t in cities[:1]] + dishes[3:] + [t for _, t in cities[1:]]:
            if t not in found:
                found.append(t)
    # dishes first then city across the combined list, capped later by caller
    return found


def _kw_tags(kw) -> list[str]:
    out: list[str] = []
    for k in kw or []:
        s = re.sub(r"\s+", " ", str(k).lower().replace("#", "")).strip()
        if not re.fullmatch(r"[a-z0-9 ]{3,24}", s) or len(s.split()) > 2:
            continue
        tag = s.replace(" ", "")
        if tag in BANNED or not _TAG_OK.match(tag) or tag in out:
            continue
        out.append(tag)
    return out


def hashtags(title: str = "", description: str = "", niche: str = "food", kw=None, source_title: str = "") -> list[str]:
    seed = _seed(title)
    n = (niche or "food").lower()
    if n != "food":
        pool = NICHE_TAGS.get(n, NICHE_TAGS["general"])
        tags = []
        for t in pool + _kw_tags(kw)[:2]:
            if t not in tags and t not in BANNED and _TAG_OK.match(t):
                tags.append(t)
        return ["#" + t for t in tags[:8]]
    broad = FOOD_BROAD[:3]
    specific = _find_specific(title, source_title, description)[:4]
    kws = [t for t in _kw_tags(kw) if t not in specific][:2]
    rot = seed % len(FOOD_MID)
    mids = FOOD_MID[rot:] + FOOD_MID[:rot]
    base = broad + specific + kws
    n_mid = min(4, MAX_TAGS - len(base))
    n_mid = max(n_mid, MIN_TAGS - len(base))
    n_mid = max(0, min(n_mid, MAX_TAGS - len(base)))
    tags: list[str] = []
    for t in broad + specific + mids[:n_mid] + kws:
        if t not in tags and t not in BANNED and _TAG_OK.match(t):
            tags.append(t)
    for t in mids + FOOD_BROAD:  # top up if de-duplication left us short
        if len(tags) >= MIN_TAGS:
            break
        if t not in tags and t not in BANNED:
            tags.append(t)
    return ["#" + t for t in tags[:MAX_TAGS]]


def build(title: str, description: str = "", credit: str = "", niche: str = "food", handle: str = "",
          kw=None, source_title: str = "") -> str:
    hook = clean_title(title)
    if len(hook) > 200:
        hook = hook[:199].rstrip() + "…"
    who = (" @" + handle.strip().lstrip("@")) if (handle or "").strip().lstrip("@") else ""
    ctas = FOOD_CTA if (niche or "food").lower() == "food" else GENERIC_CTA
    cta = ctas[_seed(title) % len(ctas)].format(who=who)
    lines = [l for l in (hook, cta) if l]
    credit = (credit or "").strip()
    if credit:
        lines.append(credit)
    tag_line = " ".join(hashtags(title, description, niche, kw, source_title))
    text = "\n".join(lines) + "\n\n" + tag_line
    if len(text) > MAX_CAPTION:  # only a very long credit can do this: keep the hashtags, trim the credit
        over = len(text) - MAX_CAPTION
        credit = credit[:max(0, len(credit) - over - 1)].rstrip() + "…"
        lines = [l for l in (hook, cta, credit if credit.strip("…") else "") if l]
        text = "\n".join(lines) + "\n\n" + tag_line
    return text[:MAX_CAPTION]
