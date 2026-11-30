"""Cinematic food films: the pure planning part, shared by the server (app/films.py) and the helper PC
(worker/film_maker.py). No network, no Skia, no database: easy to test.

* Topics: a seeded list of Indian food stories (each with a checked, hand-written fallback script) + dish names that
  show up in the app's trending keywords.
* Script: the prompt for the local AI (Ollama on the helper), parsing and validation of its JSON, and the fallback
  script when the AI's answer is not usable. Shape: {"title", "topic", "lang", "format", "source",
  "lines": [{"text", "typed", "search", "place", "year", "key"}]} -> to_skill_script() gives the skill's script.json.
* Scene: scene_plan() lays the board out (one cluster per line: a pinned photo, the hook text, a stamp / highlighter
  label / year / India map pin on the timed keyword, red string from print to print) and keys the camera to the
  narration timing. The helper's generated scene.py only turns this plan into engine items.
* Credits: credits.md and the description's photo-credit block.
"""
import json
import math
import random
import re

FORMATS = {
    # lines: what the AI is asked for / what is accepted; words: whole script
    "short": {"size": (1080, 1920), "aspect": "9:16", "ask": 7, "lines": (6, 10), "words": (60, 190), "est": 50.0},
    "long": {"size": (1920, 1080), "aspect": "16:9", "ask": 18, "lines": (15, 25), "words": (260, 650), "est": 180.0},
}
VOICES = {"en": "en-IN-NeerjaNeural", "hinglish": "hi-IN-MadhurNeural", "hi": "hi-IN-MadhurNeural"}
LANGS = ("en", "hinglish", "hi")  # hi = Hindi narration in Devanagari (Roman Hindi is mispronounced by the voices)
DEVANAGARI = re.compile(r"[ऀ-ॿ]")
EMOJI = re.compile("[\U0001F000-\U0001FAFF☀-➿️‍⬀-⯿⌀-⏿]")
CTA = {"en": "Which part surprised you most? Comment below and follow for more food stories.",
       "hinglish": "Aapko sabse zyada kya pasand aaya? Comment karo aur aise food stories ke liye follow karo.",
       "hi": "आपको सबसे ज़्यादा क्या पसंद आया? कमेंट करें और ऐसी कहानियों के लिए फ़ॉलो करें।"}
WORD = re.compile(r"[^\W\d_][\w\u0900-\u097F'’-]*")  # a word in any script (Devanagari matras are \w-marks too)

# ---------------------------------------------------------------- places (India map pins)
# The map is Commons' "India location map.svg" (equirectangular, Module:Location map/data/India bounds)
INDIA_MAP = {"commons": "File:India location map.svg", "top": 37.5, "bottom": 5.0, "left": 67.0, "right": 99.0}
PLACES = {
    "Mumbai": (19.08, 72.88), "Delhi": (28.61, 77.21), "Kolkata": (22.57, 88.36), "Chennai": (13.08, 80.27),
    "Hyderabad": (17.39, 78.49), "Lucknow": (26.85, 80.95), "Bengaluru": (12.97, 77.59), "Ahmedabad": (23.02, 72.57),
    "Amritsar": (31.63, 74.87), "Jaipur": (26.91, 75.79), "Indore": (22.72, 75.86), "Varanasi": (25.32, 82.97),
    "Udupi": (13.34, 74.75), "Puri": (19.81, 85.83), "Goa": (15.30, 74.12), "Assam": (26.20, 92.94),
    "Kerala": (10.85, 76.27), "Punjab": (31.15, 75.34), "Gujarat": (22.26, 71.19), "Odisha": (20.95, 85.10),
    "West Bengal": (22.99, 87.85), "Rajasthan": (27.02, 74.22), "Bihar": (25.10, 85.31), "Tamil Nadu": (11.13, 78.66),
    "Karnataka": (15.32, 75.71), "Maharashtra": (19.75, 75.71), "Kashmir": (33.78, 76.58), "Darjeeling": (27.04, 88.26),
    "Sikkim": (27.53, 88.51), "Pune": (18.52, 73.86), "Mysuru": (12.30, 76.64), "Bhopal": (23.26, 77.41),
    "Patna": (25.59, 85.14), "Agra": (27.18, 78.01), "Madurai": (9.93, 78.12), "Kochi": (9.93, 76.27),
    "Nagpur": (21.15, 79.09), "Surat": (21.17, 72.83), "Andhra Pradesh": (15.91, 79.74), "Bengal": (22.99, 87.85),
}
ALIASES = {"bombay": "Mumbai", "calcutta": "Kolkata", "bangalore": "Bengaluru", "madras": "Chennai", "banaras": "Varanasi",
           "benares": "Varanasi", "mysore": "Mysuru", "orissa": "Odisha", "new delhi": "Delhi", "awadh": "Lucknow"}


def find_place(text: str) -> str:
    """The first Indian city / state named in the text ('' = none). Longer names first ("West Bengal" before "Bengal")."""
    low = " " + re.sub(r"[^a-z ]", " ", (text or "").lower()) + " "
    names = sorted(list(PLACES) + list(ALIASES), key=len, reverse=True)
    for n in names:
        if f" {n.lower()} " in low:
            return ALIASES.get(n.lower(), n) if n.lower() in ALIASES else n
    return ""


def map_point(place: str) -> tuple[float, float] | None:
    """(fx, fy) fractions inside the India map picture for a place, or None."""
    p = PLACES.get(place)
    if not p:
        return None
    m = INDIA_MAP
    return (p[1] - m["left"]) / (m["right"] - m["left"]), (m["top"] - p[0]) / (m["top"] - m["bottom"])


# ---------------------------------------------------------------- seeded topics (checked facts; the fallback scripts)
def _l(text, typed, search, place="", year=""):
    return {"text": text, "typed": typed, "search": search, "place": place, "year": year}


SEEDS = [
    {"key": "biryani", "topic": "The story of biryani", "dish": "biryani", "lines": [
        _l("Did biryani really begin in India?", "DID IT BEGIN HERE?", "biryani"),
        _l("Its name comes from the Persian word birinj, which means rice.", "PERSIAN ROOTS", "biryani rice"),
        _l("In Mughal kitchens, cooks layered rice and meat and sealed the pot to cook it slowly.", "MUGHAL KITCHENS", "dum biryani"),
        _l("This slow method is called dum, and it locks in every bit of aroma.", "DUM", "biryani pot"),
        _l("Hyderabad and Lucknow each built their own famous style.", "HYDERABAD", "Hyderabadi biryani", "Hyderabad"),
        _l("Kolkata added a potato, a habit linked to Nawab Wajid Ali Shah, who moved there in 1856.", "1856", "Kolkata biryani", "", "1856"),
        _l("Which biryani is your favourite? Comment below and follow for more food stories.", "YOUR FAVOURITE?", "biryani"),
    ]},
    {"key": "vada pav", "topic": "Why vada pav is Mumbai's burger", "dish": "vada pav", "lines": [
        _l("Why do people call vada pav Mumbai's burger?", "MUMBAI'S BURGER?", "vada pav"),
        _l("It is a spicy potato fritter tucked inside a soft bread roll.", "POTATO + PAV", "vada pav"),
        _l("The pav itself came with the Portuguese, who brought bread baking to India.", "PORTUGUESE BREAD", "pav bread", "Goa"),
        _l("The first vada pav stall is often credited to Ashok Vaidya, near Dadar station in Mumbai.", "DADAR STATION", "Dadar railway station", "Mumbai"),
        _l("Mill workers needed a meal that was cheap, filling and quick to eat.", "CHEAP & FAST", "Mumbai street food"),
        _l("Fans even celebrate World Vada Pav Day on the twenty third of August.", "AUGUST 23", "vada pav stall"),
        _l("Would you pick vada pav over a burger? Comment below and follow for more food stories.", "VADA PAV OR BURGER?", "vada pav"),
    ]},
    {"key": "chai", "topic": "The history of chai in India", "dish": "chai", "lines": [
        _l("How did chai become India's favourite drink?", "INDIA'S DRINK?", "masala chai"),
        _l("In the 1830s, the British began growing tea in Assam to sell to the world.", "ASSAM TEA", "Assam tea garden", "Assam"),
        _l("For decades, most of that tea was shipped abroad, not drunk at home.", "SHIPPED ABROAD", "tea plantation India"),
        _l("In the early 1900s, tea campaigns pushed Indians to try the drink.", "TEA CAMPAIGNS", "tea stall India", "", "1900"),
        _l("Indians made it their own, boiling it with milk, sugar and spices.", "MASALA CHAI", "masala chai"),
        _l("Today, India is one of the biggest tea producers on Earth.", "TOP PRODUCER", "tea leaves"),
        _l("How do you like your chai? Comment below and follow for more food stories.", "YOUR CHAI?", "cutting chai"),
    ]},
    {"key": "jalebi", "topic": "How jalebi travelled to India", "dish": "jalebi", "lines": [
        _l("Is jalebi really an Indian sweet?", "REALLY INDIAN?", "jalebi"),
        _l("A similar fried sweet called zalabiya appears in a tenth century Arabic cookbook.", "ZALABIYA", "zalabiya"),
        _l("In Persia, a version of it was known as zolbia.", "ZOLBIA", "zoolbia"),
        _l("Traders and travellers carried the recipe along the routes into India.", "TRADE ROUTES", "jalebi making"),
        _l("Indian cooks made it crisp, bright orange and dripping with sugar syrup.", "SUGAR SYRUP", "jalebi sweet"),
        _l("In Gujarat, people love jalebi with fafda, especially on Dussehra.", "FAFDA JALEBI", "fafda jalebi", "Gujarat"),
        _l("Hot jalebi or cold? Comment below and follow for more food stories.", "HOT OR COLD?", "jalebi"),
    ]},
    {"key": "samosa", "topic": "The samosa's long journey to India", "dish": "samosa", "lines": [
        _l("What if the samosa started its life far away from India?", "NOT FROM INDIA?", "samosa"),
        _l("In Central Asia, a stuffed pastry called sambosa was popular with travellers.", "SAMBOSA", "samsa pastry"),
        _l("The poet Amir Khusrau wrote about samosas served to nobles in Delhi.", "AMIR KHUSRAU", "samosa plate", "Delhi"),
        _l("Back then it was filled with minced meat, not potato.", "MINCED MEAT", "keema samosa"),
        _l("Potatoes reached India only after the Portuguese brought them.", "PORTUGUESE POTATO", "potatoes"),
        _l("Now the potato samosa is one of India's most loved snacks.", "INDIA'S SNACK", "samosa chutney"),
        _l("Samosa with chutney or with chai? Comment below and follow for more food stories.", "CHUTNEY OR CHAI?", "samosa"),
    ]},
    {"key": "butter chicken", "topic": "How butter chicken was born", "dish": "butter chicken", "lines": [
        _l("Did you know butter chicken began as a way to use leftovers?", "FROM LEFTOVERS?", "butter chicken"),
        _l("The story begins at Moti Mahal, a restaurant in Delhi, soon after 1947.", "MOTI MAHAL", "Moti Mahal Delhi", "Delhi"),
        _l("Its cooks had tandoori chicken left over at the end of the day.", "TANDOORI CHICKEN", "tandoori chicken"),
        _l("They simmered it in a gravy of tomato, butter and cream.", "TOMATO + BUTTER", "butter chicken curry"),
        _l("The rich, mild curry became a favourite across India and then the world.", "WORLD FAVOURITE", "murgh makhani"),
        _l("Many people still call it murgh makhani.", "MURGH MAKHANI", "chicken makhani"),
        _l("Butter chicken with naan or with rice? Comment below and follow for more food stories.", "NAAN OR RICE?", "butter chicken naan"),
    ]},
    {"key": "pani puri", "topic": "Pani puri, golgappa or puchka?", "dish": "pani puri", "lines": [
        _l("Is it pani puri, golgappa or puchka?", "ONE SNACK, 3 NAMES", "pani puri"),
        _l("In Mumbai, people call it pani puri.", "PANI PURI", "pani puri", "Mumbai"),
        _l("In Delhi, the same crisp shells are called golgappe.", "GOLGAPPE", "golgappa", "Delhi"),
        _l("In Kolkata, they are puchka, usually with a tangy potato filling.", "PUCHKA", "puchka", "Kolkata"),
        _l("In Odisha, many people call them gupchup.", "GUPCHUP", "gupchup", "Odisha"),
        _l("Whatever the name, it is filled with spicy, tangy water and eaten in one bite.", "ONE BITE", "pani puri water"),
        _l("What do you call it? Comment your city and follow for more food stories.", "WHAT DO YOU CALL IT?", "pani puri"),
    ]},
    {"key": "gulab jamun", "topic": "Where gulab jamun got its name", "dish": "gulab jamun", "lines": [
        _l("Why is gulab jamun called gulab jamun?", "WHY THIS NAME?", "gulab jamun"),
        _l("Gulab comes from Persian words for flower and water, meaning rose water.", "ROSE WATER", "rose water"),
        _l("The sugar syrup was traditionally scented with rose water.", "ROSE SYRUP", "gulab jamun syrup"),
        _l("Jamun is an Indian fruit of a similar size and dark colour.", "JAMUN FRUIT", "Syzygium cumini fruit"),
        _l("The balls are made from milk solids, fried slowly, then soaked in syrup.", "MILK SOLIDS", "gulab jamun"),
        _l("It is now a must at Indian weddings and festivals.", "FESTIVAL SWEET", "Indian sweets"),
        _l("Warm or cold gulab jamun? Comment below and follow for more food stories.", "WARM OR COLD?", "gulab jamun"),
    ]},
    {"key": "rasgulla", "topic": "The sweet war over rasgulla", "dish": "rasgulla", "lines": [
        _l("Why did two Indian states argue over one sweet?", "SWEET WAR", "rasgulla"),
        _l("West Bengal and Odisha both claim the rasgulla as their own.", "BENGAL VS ODISHA", "rasgulla", "West Bengal"),
        _l("In Odisha, the rasagola is linked to the Jagannath temple in Puri.", "PURI", "Jagannath Temple Puri", "Puri"),
        _l("In Kolkata, Nobin Chandra Das made his spongy rasgulla famous in 1868.", "1868", "rasgulla sweet", "", "1868"),
        _l("In 2017, West Bengal got a GI tag for its rasogolla.", "GI TAG", "rosogolla", "", "2017"),
        _l("Two years later, Odisha got one for its rasagola too.", "ODISHA TOO", "rasagola"),
        _l("Team Bengal or team Odisha? Comment below and follow for more food stories.", "WHICH TEAM?", "rasgulla"),
    ]},
    {"key": "pav bhaji", "topic": "How pav bhaji fed Mumbai's traders", "dish": "pav bhaji", "lines": [
        _l("Who was pav bhaji first made for?", "MADE FOR WHOM?", "pav bhaji"),
        _l("The story goes that Mumbai's cotton traders worked late into the night.", "COTTON TRADERS", "pav bhaji", "Mumbai"),
        _l("They needed a hot, quick meal close to the market.", "QUICK MEAL", "Mumbai street food stall"),
        _l("Vendors mashed vegetables with spices and lots of butter on a big pan.", "VEGGIES + BUTTER", "pav bhaji tawa"),
        _l("Served with soft buttered pav, it became an instant hit.", "BUTTERED PAV", "pav bread"),
        _l("Today it is one of the most loved street foods in the city.", "STREET FOOD STAR", "pav bhaji Mumbai"),
        _l("Extra butter or extra spice? Comment below and follow for more food stories.", "BUTTER OR SPICE?", "pav bhaji"),
    ]},
    {"key": "kulfi", "topic": "Kulfi, the ice cream before freezers", "dish": "kulfi", "lines": [
        _l("How did people make ice cream before freezers?", "NO FREEZERS?", "kulfi"),
        _l("Kulfi became popular in the Mughal era, in North India.", "MUGHAL ERA", "kulfi matka"),
        _l("Milk was boiled down for hours until it turned thick and sweet.", "SLOW-BOILED MILK", "rabri"),
        _l("It was packed into metal cones and chilled in ice mixed with saltpetre.", "ICE + SALTPETRE", "kulfi mould"),
        _l("That is why kulfi is dense and creamy, not airy like ice cream.", "DENSE & CREAMY", "kulfi falooda"),
        _l("Pistachio, saffron and cardamom are the classic flavours.", "PISTA KESAR", "pistachio kulfi"),
        _l("Which kulfi flavour is your favourite? Comment below and follow for more food stories.", "YOUR FLAVOUR?", "kulfi"),
    ]},
    {"key": "dosa", "topic": "How the dosa conquered India", "dish": "dosa", "lines": [
        _l("How did a South Indian breakfast win over all of India?", "ALL-INDIA FAVOURITE", "masala dosa"),
        _l("Dosa is made from a fermented batter of rice and urad dal.", "FERMENTED BATTER", "dosa batter"),
        _l("It has been part of South Indian kitchens for centuries.", "CENTURIES OLD", "dosa tawa"),
        _l("The masala dosa, with spiced potato inside, is often linked to Udupi in Karnataka.", "UDUPI", "masala dosa", "Udupi"),
        _l("Udupi restaurants carried it to cities across India.", "UDUPI HOTELS", "South Indian restaurant"),
        _l("Today you can find paper dosa, rava dosa and even cheese dosa.", "SO MANY DOSAS", "paper dosa"),
        _l("Plain or masala dosa? Comment below and follow for more food stories.", "PLAIN OR MASALA?", "dosa"),
    ]},
]
# one-sentence story (goal -> obstacle -> response -> payoff) and story structure of each seed
_SEED_STORY = {
    "biryani": ("origin_mystery", "We go looking for biryani's birthplace, but its Persian name points away from India; Mughal "
                "kitchens and slow dum cooking carried it in, and Indian cities turned it into styles of their own."),
    "vada pav": ("problem_solution", "Mumbai's mill workers needed a cheap, fast meal; there was no time for a sit-down lunch, so a "
                 "street vendor put a potato vada in Portuguese bread, and the city got its own burger."),
    "chai": ("transformation", "Tea was grown in Assam to be shipped abroad, not drunk at home; campaigns and Indian kitchens "
             "boiled it with milk and spices, and chai became the country's drink."),
    "jalebi": ("journey_map", "A fried sweet starts in the Arab and Persian world, far from India; traders carry it along the "
               "routes, and Indian cooks turn it into the bright, syrupy jalebi."),
    "samosa": ("transformation", "A meat-filled Central Asian pastry has to travel to India; the potato it needs arrives only with "
               "the Portuguese, and the potato samosa becomes India's snack."),
    "butter chicken": ("problem_solution", "A Delhi kitchen is left with unsold tandoori chicken; instead of wasting it, cooks "
                       "simmer it in tomato, butter and cream, and create a world favourite."),
    "pani puri": ("journey_map", "We follow one snack across India, but every city gives it another name; from Mumbai to Delhi, "
                  "Kolkata and Odisha it changes, yet the one-bite magic stays the same."),
    "gulab jamun": ("myth_vs_fact", "The name gulab jamun seems to promise roses and jamun fruit; the Persian words and the fruit's "
                    "look explain it, and the sweet earns its place at every festival."),
    "rasgulla": ("rivalry", "Two states both claim the rasgulla; each brings its own history, and in the end both win a GI tag "
                 "for their own version."),
    "pav bhaji": ("problem_solution", "Mumbai's late-working traders needed hot food fast; vendors mashed vegetables with butter "
                  "on one big pan, and pav bhaji became a street food star."),
    "kulfi": ("problem_solution", "People wanted ice cream long before freezers; slow-boiled milk in metal cones chilled with ice "
              "and saltpetre solved it, giving kulfi its dense, creamy bite."),
    "dosa": ("journey_map", "A South Indian breakfast sets out to win the whole country; Udupi restaurants carry it from Karnataka "
             "to every city, and today India eats dozens of kinds."),
}
for _s in SEEDS:
    _s["structure"], _s["story"] = _SEED_STORY[_s["key"]]
SEED_BY_KEY = {s["key"]: s for s in SEEDS}

# ---------------------------------------------------------------- story structures (from the "animated short film" skill)
# Each film has a one-sentence story with goal -> obstacle -> response -> payoff, told in causal beats (each causes the
# next; the obstacle is shown before it is overcome). The structure rotates: never the same one twice in a row.
BEATS = ("hook", "obstacle", "response", "payoff", "coda")
STRUCTURES = {
    "origin_mystery": {"name": "Origin mystery", "beats": [
        ("hook", "a surprising question about where the dish really comes from"),
        ("obstacle", "the clue that points somewhere unexpected (a name, a country, an old record)"),
        ("response", "how people, rulers or kitchens carried it forward, step by step"),
        ("payoff", "how India made it its own (the answer to the opening question)"),
        ("coda", "ask viewers a question and to follow for more food stories")]},
    "myth_vs_fact": {"name": "Myth vs fact", "beats": [
        ("hook", "a popular belief or a puzzling name, asked as a question"),
        ("obstacle", "why the belief seems true"),
        ("response", "the real facts, one at a time"),
        ("payoff", "the verdict that settles it"),
        ("coda", "ask viewers a question and to follow for more food stories")]},
    "journey_map": {"name": "Journey map", "beats": [
        ("hook", "the dish starts far away or in one place"),
        ("obstacle", "the distance or barrier it had to cross"),
        ("response", "who carried it and the stops along the way (name real places)"),
        ("payoff", "where it arrived and how it changed there"),
        ("coda", "ask viewers a question and to follow for more food stories")]},
    "rivalry": {"name": "Rivalry", "beats": [
        ("hook", "two sides claim the same dish"),
        ("obstacle", "each side's claim, one after the other"),
        ("response", "the evidence and what decided it"),
        ("payoff", "how it ended"),
        ("coda", "ask viewers which side they are on and to follow for more food stories")]},
    "problem_solution": {"name": "Problem and fix", "beats": [
        ("hook", "the dish was born from a problem, asked as a question"),
        ("obstacle", "the problem people faced (time, money, leftovers, heat)"),
        ("response", "the clever fix someone tried"),
        ("payoff", "how the fix became famous"),
        ("coda", "ask viewers a question and to follow for more food stories")]},
    "transformation": {"name": "Then and now", "beats": [
        ("hook", "the dish once looked or tasted very different"),
        ("obstacle", "what it was at first, and what was missing"),
        ("response", "the changes, step by step"),
        ("payoff", "what it is today"),
        ("coda", "ask viewers a question and to follow for more food stories")]},
}
STRUCTURE_ORDER = list(STRUCTURES)
SOUNDS = ("pop", "whoosh", "stamp", "impact", "boom", "ticks", "marker", "pencil", "riser", "heartbeat", "slide", "shimmer")
CAMERAS = ("push", "close", "wide", "map", "pan")


def next_structure(last: str | None, preferred: str | None = None, seed: int = 0) -> str:
    """The structure for the next film: the topic's own one when it differs from the last film's, else the next in
    the rotation (never the same one twice in a row)."""
    if preferred in STRUCTURES and preferred != last:
        return preferred
    order = STRUCTURE_ORDER[seed % len(STRUCTURE_ORDER):] + STRUCTURE_ORDER[:seed % len(STRUCTURE_ORDER)]
    return next(s for s in order if s != last)


def beat_roles(n: int) -> list[str]:
    """Beat of each of n lines: hook first, coda last, the body split obstacle -> response -> payoff (payoff last before
    the coda, so the obstacle is always shown before it is resolved)."""
    if n <= 2:
        return ["hook", "coda"][:n]
    body = n - 2
    ob = max(1, round(body * 0.3))
    pay = 1
    res = max(1, body - ob - pay)
    roles = ["hook"] + ["obstacle"] * ob + ["response"] * res + ["payoff"] * pay
    return (roles + ["coda"])[:n] if len(roles) + 1 >= n else roles + ["response"] * (n - 1 - len(roles)) + ["coda"]
# dish words the trending keywords are searched for (a dish with a seed uses the seed's topic)
DISHES = sorted(set(SEED_BY_KEY) | {"chole bhature", "momos", "idli", "poha", "dhokla", "kachori", "lassi", "paneer tikka",
                                     "tandoori chicken", "rajma chawal", "misal pav", "litti chokha", "rogan josh",
                                     "nihari", "kheer", "halwa", "laddu", "barfi", "pakora", "bhel puri", "dabeli",
                                     "khichdi", "paratha", "naan", "biryani", "thali", "filter coffee", "sambar"},
               key=len, reverse=True)


def norm_topic(t: str) -> str:
    return re.sub(r"[^a-z0-9ऀ-ॿ]+", " ", (t or "").lower()).strip()  # (Devanagari kept: Hindi topics / lines)


HI_DISH = {"समोसा": "samosa", "समोसे": "samosa", "गुलाब जामुन": "gulab jamun", "रसगुल्ला": "rasgulla", "रसगुल्ले": "rasgulla",
           "रसगोला": "rasgulla", "जलेबी": "jalebi", "पानी पूरी": "pani puri", "गोलगप्पा": "pani puri", "वड़ा पाव": "vada pav",
           "पाव भाजी": "pav bhaji", "छोले भटूरे": "chole bhature", "कुल्फ़ी": "kulfi", "कुल्फी": "kulfi", "बिरयानी": "biryani",
           "चाय": "chai", "डोसा": "dosa", "मोमो": "momos"}


def dish_of(topic: str) -> str:
    for hi_name, d in sorted(HI_DISH.items(), key=lambda kv: -len(kv[0])):
        if hi_name in (topic or ""):
            return d
    low = " " + norm_topic(topic) + " "
    for d in DISHES:
        if f" {d} " in low:
            return d
    return ""


def topic_for_dish(dish: str, lang: str = "en") -> str:
    if lang == "hi":
        from .film_seeds_hi import HI_SEEDS

        if dish in HI_SEEDS:
            return HI_SEEDS[dish]["topic"]
    s = SEED_BY_KEY.get(dish)
    return s["topic"] if s else f"The story of {dish}"


# ---------------------------------------------------------------- script: prompt, parsing, validation, fallback
def script_prompt(topic: str, lang: str, fmt: str, structure: str = "origin_mystery") -> str:
    f = FORMATS[fmt]
    n = f["ask"]
    st = STRUCTURES.get(structure) or STRUCTURES["origin_mystery"]
    secs = "45 to 60 seconds" if fmt == "short" else "2 to 3 minutes"
    lang_rule = {"en": "Write every line in simple, spoken English.",
                 "hinglish": "Write every line in Hinglish: Hindi words written in English (Roman) letters. Never use Devanagari.",
                 "hi": "Write every line (text) in simple spoken Hindi in Devanagari script (no English letters in text). "
                       "label: 1 to 3 Hindi words in Devanagari."}.get(lang, "Write every line in simple, spoken English.")
    beats = "; ".join(f"{b} = {d}" for b, d in st["beats"])
    ex = SEED_BY_KEY["dosa" if dish_of(topic) == "kulfi" else "kulfi"]
    roles = beat_roles(len(ex["lines"]))
    example = json.dumps({"title": ex["topic"], "story": ex["story"],
                          "lines": [{"beat": r, "text": x["text"], "label": x["typed"], "search": x["search"], "place": x["place"],
                                     "sound": {"hook": "boom", "obstacle": "impact", "response": "pop", "payoff": "boom",
                                               "coda": "riser"}[r]} for r, x in zip(roles, ex["lines"])]}, ensure_ascii=False)
    return (
        f"Example answer for another topic (copy this exact shape, write NEW content):\n{example}\n\n"
        f"You write the narration for a {secs} YouTube video about Indian food history. Topic: {topic}.\n"
        f"Story structure: {st['name']}. Beats in order: {beats}.\n"
        "First write the whole story as ONE sentence with a goal, an obstacle, a response and a payoff. Then tell it in "
        "lines where each line causes the next. Show the obstacle before it is overcome. Start with the hook at once "
        "(no greeting, no slow opening). The payoff answers the hook, right before the last line.\n"
        "Answer with JSON only, in exactly this shape:\n"
        '{"title": "short catchy title", "story": "one sentence: goal, obstacle, response, payoff", '
        '"lines": [{"beat": "hook|obstacle|response|payoff|coda", "text": "one sentence", "label": "2-3 WORDS", '
        '"search": "photo search words", "place": "Indian city or state or empty", '
        '"sound": "pop|whoosh|stamp|impact|boom|ticks|marker|riser"}]}\n'
        f"Rules: exactly {n} lines, with these beats in this order: {', '.join(beat_roles(n))}. A beat can take "
        "several lines. Each line is ONE idea in 10 to 18 words (a full spoken sentence, never a heading). Use only facts that are well known and "
        "certainly true; if a detail is uncertain, start it with 'The story goes'. "
        f"The last line (beat coda) asks viewers to comment and to follow for more food stories. {lang_rule} "
        "label: 1 to 3 English words in CAPITALS shown on screen for that line. "
        "search: 1 to 3 English words that find a real photo of the dish, ingredient or place on Wikimedia Commons. "
        "place: the Indian city or state the line talks about, or an empty string. "
        "No hashtags, no emojis, no scene directions, no numbering."
    )


def parse_json(raw: str):
    """The first JSON object in the model's answer (it sometimes wraps it in text or ``` fences)."""
    if isinstance(raw, dict):
        return raw
    raw = (raw or "").strip()
    raw = re.sub(r"^```(?:json)?|```$", "", raw, flags=re.M).strip()
    try:
        return json.loads(raw)
    except ValueError:
        pass
    a, b = raw.find("{"), raw.rfind("}")
    if 0 <= a < b:
        try:
            return json.loads(raw[a:b + 1])
        except ValueError:
            return None
    return None


def _clean_text(t) -> str:
    t = EMOJI.sub("", str(t or ""))
    t = re.sub(r"#\w+", "", t)
    t = re.sub(r"(?i)^(line\s*\d+|fact\s*\w+|narrator|voice ?over)\s*[:.-]\s*", "", t.strip())
    t = re.sub(r"^\s*[-*\d.)]+\s+", "", t)
    t = re.sub(r"[\[\(][^\]\)]*(scene|music|cut|shot)[^\]\)]*[\]\)]", "", t, flags=re.I)
    t = t.replace("“", "").replace("”", "").replace('"', "")
    return re.sub(r"\s+", " ", t).strip()


def _spoken_words(text: str) -> set:
    return {w.lower().strip("'’") for w in WORD.findall(text or "")} | set(re.findall(r"\d+", text or ""))


def _typed(label, text: str) -> str:
    """The words on screen for a line (1-4 words). They must be said in the line: an AI typo ("SOSMASA") or a label
    left over after the line was edited is replaced by the line's longest content word. Latin labels are capitals;
    Devanagari labels stay as they are (for Hindi films)."""
    deva = bool(DEVANAGARI.search(str(label or "")))
    allowed = r"[^A-Za-z0-9\u0900-\u097F &+'?!-]" if deva else r"[^A-Za-z0-9 &+'?!-]"
    lab = re.sub(allowed, "", str(label or "")).strip()
    lab = re.sub(r"\s+", " ", lab if deva else lab.upper())
    words = lab.split()
    spoken = _spoken_words(text)
    alpha = [w.lower().strip("'?!") for w in words if re.search(r"[A-Z]{3,}", w)]  # (the port: Latin words only)
    unspoken = bool(alpha) and not any(w in spoken or w.rstrip("s") in spoken or w + "s" in spoken for w in alpha)
    if deva:  # a Devanagari label: at least one of its words is spoken (a number counts)
        dw = [w.strip("?!") for w in words if DEVANAGARI.search(w) or w.isdigit()]
        unspoken = bool(dw) and not any(w in spoken or any(s.startswith(w[:3]) for s in spoken if len(w) >= 3) for w in dw)
    if not words or len(words) > 4 or len(lab) > 22 or lab.lower() in BEATS or unspoken:
        if DEVANAGARI.search(text or ""):
            cand = [w for w in WORD.findall(text) if DEVANAGARI.search(w) and len(w) >= 3]
            lab = (max(cand, key=len) if cand else "")[:18]
        else:
            cand = [w for w in re.findall(r"[A-Za-z]{4,}", text) if w.lower() not in _STOP]
            lab = (max(cand, key=len) if cand else "").upper()[:18]
    return lab


_STOP = {"this", "that", "with", "from", "they", "their", "there", "which", "what", "when", "were", "have", "been", "your",
         "into", "every", "about", "would", "comment", "follow", "below", "more", "food", "stories", "also", "then",
         "than", "only", "even", "very", "just", "people", "today", "still", "made", "make", "most", "many", "much"}


def _key_word(text: str, typed: str) -> str:
    """The word of the line the hit (stamp / highlight) lands on: a word of the label that is spoken, else the
    longest content word."""
    words = WORD.findall(text or "")
    low = {w.lower(): w for w in words}
    for w in WORD.findall(typed or ""):
        if w.lower() in low and len(w) >= 2:
            return low[w.lower()]
    cand = [w for w in words if w.lower() not in _STOP and len(w) >= 4]
    return max(cand, key=len) if cand else (words[0] if words else "")


def _search(v, text: str, dish: str) -> str:
    s = re.sub(r"[^A-Za-z ]", " ", str(v or "")).strip()
    s = " ".join(s.split()[:4])
    return s if len(s) >= 3 else (dish or " ".join(re.findall(r"[A-Za-z]{4,}", text)[:2]) or "Indian food")


def _year(text: str) -> str:
    m = re.search(r"\b(1[0-9]{3}|20[0-2][0-9])\b", text)
    return m.group(1) if m else ""


def annotate(script: dict) -> dict:
    """For every line (beat) record place, what the camera shows, the continuing state and the sound cue (the skill's
    beat table). Beats the AI gave are kept when they are in a story order; otherwise they come from the position."""
    lines = script["lines"]
    given = [x.get("beat") for x in lines]
    roles = given if story_order_ok(given) else beat_roles(len(lines))
    dish = dish_of(script.get("topic", "")) or "the dish"
    for i, (x, role) in enumerate(zip(lines, roles), 1):
        x["beat"] = role
        cam = x.get("camera") if x.get("camera") in CAMERAS else None
        if not cam:
            cam = ("push" if role == "hook" else "map" if x.get("place") else "close" if role == "payoff" else
                   "wide" if role == "coda" else "pan" if role == "obstacle" else ("push" if i % 2 else "close"))
        x["camera"] = cam
        snd = x.get("sound") if x.get("sound") in SOUNDS else None
        x["sound"] = snd or {"hook": "boom", "obstacle": "impact", "response": "pop", "payoff": "boom", "coda": "riser"}[role]
        x["state"] = (f"one board, {dish} story; photo {i} pinned" + ("" if i == 1 else f", red string from photo {i - 1}")
                      + (f"; pin on {x['place']}" if x.get("place") else ""))
        x["shows"] = {"push": "camera already moving, pushes in on the photo and the big words",
                      "close": "close push onto the photo as the key word lands",
                      "wide": "pull back to the whole board (final wide composition)",
                      "map": f"India map, pin drops on {x.get('place') or 'the place'}",
                      "pan": "travels along the red string to the next photo"}[cam]
    if not script.get("story"):
        pick = {r: x["text"] for x, r in zip(lines, roles) if r not in ("coda",)}
        script["story"] = "; ".join(pick[r] for r in ("hook", "obstacle", "response", "payoff") if r in pick)[:400]
    return script


def story_order_ok(beats: list) -> bool:
    """hook first, coda last, at least one obstacle, response and payoff, and obstacle -> response -> payoff in order."""
    if not beats or any(b not in BEATS for b in beats) or beats[0] != "hook" or beats[-1] != "coda":
        return False
    try:
        o, r, p = beats.index("obstacle"), beats.index("response"), max(i for i, b in enumerate(beats) if b == "payoff")
    except ValueError:
        return False
    rank = {"hook": 0, "obstacle": 1, "response": 2, "payoff": 3, "coda": 4}
    mono = all(rank[a] <= rank[b] for a, b in zip(beats, beats[1:]))
    return o < r < p and mono


def validate_script(obj, topic: str, lang: str, fmt: str, structure: str = "", min_words: int | None = None) -> tuple[dict | None, list[str]]:
    """(normalised script, []) when usable, else (None, problems)."""
    f = FORMATS[fmt]
    probs = []
    if not isinstance(obj, dict) or not isinstance(obj.get("lines"), list):
        return None, ["not a JSON object with a list of lines"]
    dish = dish_of(topic)
    lines, seen = [], set()
    for raw in obj["lines"]:
        if isinstance(raw, str):
            raw = {"text": raw}
        if not isinstance(raw, dict):
            continue
        text = _clean_text(raw.get("text") or raw.get("line") or raw.get("narration"))
        if not text:
            continue
        nw = len(text.split())
        if nw < 4 or nw > 30:
            probs.append(f"line of {nw} words")
            continue
        if re.search(r"https?://|www\.", text):
            probs.append("a link in a line")
            continue
        if lang == "hinglish" and DEVANAGARI.search(text):
            probs.append("Devanagari letters in a Hinglish line")
            continue
        if lang == "hi" and (len(DEVANAGARI.findall(text)) < 0.6 * len(re.findall(r"\w", text))):
            probs.append("a Hindi line not in Devanagari")
            continue
        k = norm_topic(text)
        if k in seen:
            continue
        seen.add(k)
        typed = _typed(raw.get("label") or raw.get("typed"), text)
        place = str(raw.get("place") or "").strip()
        place = place if place in PLACES else (find_place(place) or find_place(text))
        beat = str(raw.get("beat") or "").strip().lower()
        lines.append({"text": text, "typed": typed, "search": _search(raw.get("search"), text, dish), "place": place,
                      "year": _year(text), "key": _key_word(text, typed), "beat": beat if beat in BEATS else "",
                      "sound": str(raw.get("sound") or "").strip().lower()})
    lo, hi = f["lines"]
    if len(lines) > hi:
        lines = lines[:hi - 1] + [lines[-1]]  # keep the closing call to action
    if len(lines) < lo:
        return None, probs + [f"only {len(lines)} usable lines (at least {lo})"]
    words = sum(len(x["text"].split()) for x in lines)
    if not (min_words or f["words"][0]) <= words <= f["words"][1]:
        return None, probs + [f"{words} words in all (wanted {f['words'][0]}-{f['words'][1]})"]
    first = lines[0]["text"]
    if len(first.split()) > 18:
        return None, probs + ["the first line is too long for a hook"]
    if not re.search(r"(?i)comment|follow|कमेंट|फ़ॉलो|फॉलो", lines[-1]["text"]):
        lines.append(_cta_line(lang))
    lines[-1]["beat"] = "coda"
    if lines[0].get("beat") not in ("", "hook"):
        return None, probs + ["the first line is not the hook"]
    given = [x["beat"] for x in lines]
    if all(given[1:-1]) and not story_order_ok(["hook"] + given[1:]):
        return None, probs + ["the beats are out of story order (the obstacle must come before its fix, the payoff last)"]
    title = _clean_text(obj.get("title"))[:80] or topic
    story = _clean_text(obj.get("story"))[:400]
    out = {"title": title, "topic": topic, "lang": lang, "format": fmt, "source": "ai", "structure": structure or "",
           "story": story, "lines": lines}
    return annotate(out), []


def _cta_line(lang: str) -> dict:
    t = CTA.get(lang, CTA["en"])
    hi = lang == "hi"
    return {"text": t, "typed": "कमेंट करें" if hi else "COMMENT BELOW", "search": "", "place": "", "year": "",
            "key": "कमेंट" if hi else "comment", "beat": "coda"}


GENERIC = [
    ("What makes {dish} so special to millions of Indians?", "WHY SO SPECIAL?"),
    ("Every region of India makes {dish} a little differently.", "EVERY REGION"),
    ("Street vendors and home cooks each swear by their own recipe.", "OWN RECIPE"),
    ("The spices, the smell and the first bite are what people remember.", "THE FIRST BITE"),
    ("Recipes like this are handed down from one generation to the next.", "HANDED DOWN"),
    ("That is why every plate of {dish} tells a small story of its own.", "A SMALL STORY"),
]


def hindi_fallback(topic: str, fmt: str, structure: str = "") -> dict | None:
    """The checked Hindi (Devanagari) seed of the topic's dish (app/film_seeds_hi.py), or None."""
    from .film_seeds_hi import HI_ORDER, HI_SEEDS

    d = dish_of(topic)
    if d not in HI_SEEDS:
        return None
    lines = [dict(x) for x in HI_SEEDS[d]["lines"]]
    if fmt == "long":  # three checked Hindi stories in one film
        i0 = HI_ORDER.index(d)
        trio = [HI_ORDER[(i0 + k * 3) % len(HI_ORDER)] for k in range(3)]
        lines = [_l("तीन मशहूर चीज़ें, तीन हैरान करने वाली कहानियाँ।", "तीन कहानियाँ", "food")]
        lines[0]["key"] = "कहानियाँ"
        for k in trio:
            lines += [dict(x) for x in HI_SEEDS[k]["lines"][:-1]]
        lines.append(_cta_line("hi"))
        lines = lines[:FORMATS["long"]["lines"][1]]
        topic = " / ".join(HI_SEEDS[k]["topic"] for k in trio)
    else:
        topic = HI_SEEDS[d]["topic"]
    seed = SEED_BY_KEY.get(d) or {}
    for x in lines:
        x["year"] = x.get("year") or _year(x["text"])
        x["place"] = x.get("place") or ""
        x["key"] = x.get("key") or _key_word(x["text"], x["typed"])
        x["typed"] = _typed(x.get("typed"), x["text"])
        x["beat"] = ""
    out = {"title": topic, "topic": topic, "lang": "hi", "format": fmt, "source": "fallback",
           "structure": seed.get("structure") or structure or "origin_mystery", "story": seed.get("story", ""), "lines": lines}
    return annotate(out)


def fallback_script(topic: str, lang: str, fmt: str, structure: str = "") -> dict:
    """A usable script without the AI: the seeded topic's checked lines, or careful general lines about the dish."""
    if lang == "hi":
        hi = hindi_fallback(topic, fmt, structure)
        if hi is not None:
            return hi
    dish = dish_of(topic) or "this dish"
    seed = SEED_BY_KEY.get(dish_of(topic))
    story = ""
    if seed:
        lines = [dict(x) for x in seed["lines"]]
        topic = seed["topic"]
        structure, story = seed["structure"], seed["story"]
    else:
        lines = [_l(t.format(dish=dish), typed, dish) for t, typed in GENERIC]
        lines.append(_l(CTA["en"], "COMMENT BELOW", dish))
        structure = "transformation"
        story = (f"{dish.capitalize()} is loved everywhere, but every region cooks it its own way; families hand their "
                 f"recipes down, and every plate ends up telling its own small story.")
    if fmt == "long" and seed:  # a long film without the AI: three checked stories in one film (about 2 minutes)
        i0 = SEEDS.index(seed)
        trio = [SEEDS[(i0 + k * 4) % len(SEEDS)] for k in range(3)]
        names = [s["dish"] for s in trio]
        lines = [_l(f"{names[0].capitalize()}, {names[1]} and {names[2]}: three famous foods, three surprising stories.",
                    "THREE FOOD STORIES", names[0])]
        for k, s in enumerate(trio):
            body = [dict(x) for x in s["lines"][:-1]]
            body[0] = dict(body[0], text=("First" if k == 0 else "Next" if k == 1 else "Finally") + ", " + body[0]["text"][0].lower()
                           + body[0]["text"][1:])
            lines += body
        lines.append(_l("Three dishes, three journeys, and every one of them now feels completely Indian.", "ALL INDIAN NOW", names[0]))
        lines.append(_l("Which story surprised you most? Comment below and follow for more food stories.", "COMMENT BELOW", names[0]))
        lines = lines[:FORMATS["long"]["lines"][1]]
        topic = f"The stories of {names[0]}, {names[1]} and {names[2]}"
        story = (f"Three foods India loves seem home-grown, but each one hides a journey or a problem; traders, kitchens and "
                 f"clever cooks carried them through it, and today {names[0]}, {names[1]} and {names[2]} are all Indian.")
        structure = "journey_map"
    elif fmt == "long":  # no seed: the general lines, then the call
        extra = [_l(t.format(dish=dish), typed, dish) for t, typed in GENERIC]
        body = lines[:-1] + [x for x in extra if norm_topic(x["text"]) not in {norm_topic(y["text"]) for y in lines}]
        while len(body) < FORMATS["long"]["lines"][0] - 1:
            body.append(_l(f"Next time you eat {dish}, think of the long road it took to reach your plate.", "THE LONG ROAD", dish))
            body.append(_l(f"Tell a friend one thing you learned today about {dish}.", "TELL A FRIEND", dish))
        lines = body[:FORMATS["long"]["lines"][1] - 1] + [lines[-1]]
    for x in lines:
        x["year"] = x.get("year") or _year(x["text"])
        x["place"] = x.get("place") or ""
        x["key"] = _key_word(x["text"], x["typed"])
        x["beat"] = ""
    out = {"title": topic, "topic": topic, "lang": "en", "format": fmt, "source": "fallback", "structure": structure,
           "story": story, "lines": lines}
    return annotate(out)


def to_skill_script(script: dict) -> dict:
    """The skill's script.json shape (takes of lines with text / spoken / hero / typed / gap_after)."""
    lines = []
    for i, x in enumerate(script["lines"], 1):
        lines.append({"id": i, "text": x["text"], "spoken": x["text"], "hero": x.get("search") or "", "typed": x.get("typed") or "",
                      "gap_after": 0.32 if i < len(script["lines"]) else 0.0})
    return {"title": script["title"], "takes": [{"take": "T01", "lines": lines}],
            "fact_notes": [f"source: {script.get('source', 'ai')}"]}


# ---------------------------------------------------------------- timing helpers (the skill's Doc.W, without the engine)
def _letters(s: str) -> int:
    return len(re.findall(r"\w", s or ""))  # any script (Devanagari letters and matras count)


def word_time(seg: dict, word: str) -> float:
    vo = seg["vo"]
    idx = vo.lower().find((word or "").lower()) if word else -1
    if idx < 0:
        return seg["start"] + 0.25 * (seg["end"] - seg["start"])
    return seg["start"] + (seg["end"] - seg["start"]) * _letters(vo[:idx]) / max(1, _letters(vo)) + 0.04


def timing_from(durations: list[float], texts: list[str], lead: float = 0.12, gap: float = 0.32, tail: float = 2.6) -> dict:
    # lead: the voice starts almost at once (already moving at 0.0 s); tail: the last 2-3 s hold the payoff's final
    # wide composition (the skill's "reserve time for payoff and a final wide composition")
    """timing.json (as build_narration.py writes it) from per-line voice lengths."""
    segs, cur = [], lead
    for i, (d, t) in enumerate(zip(durations, texts), 1):
        segs.append({"id": i, "scene": i, "caption": t, "vo": t, "start": round(cur, 3), "end": round(cur + d, 3), "duration": round(d, 3)})
        cur += d + (gap if i < len(durations) else 0)
    return {"total_duration": round(cur + tail, 3), "lead_in": lead, "tail_out": tail, "tempo": 1.0, "segments": segs}


# ---------------------------------------------------------------- the scene plan
def _wrap2(text: str, n: int = 14) -> list[str]:
    words, rows, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > n:
            rows.append(cur)
            cur = w
        else:
            cur = (cur + " " + w).strip()
    rows.append(cur)
    if len(rows) > 2:
        rows = [" ".join(words[:len(words) // 2]), " ".join(words[len(words) // 2:])]
    return rows


def _fit(text: str, size: float, maxw: float) -> float:
    """Font size so a line of condensed caps (Anton: about 0.5 em a letter) fits maxw world px."""
    return max(150.0, min(size, maxw / max(1.0, 0.5 * len(text))))


def scene_plan(script: dict, timing: dict, meta: dict, fmt: str, seed: int = 7, has_map: bool = False) -> dict:
    """Every item and camera key of the film, from the script, the narration timing and the photo sizes.
    meta: {photo key: {"w", "h"}} (P01.. one per line in order of use; "MAP" = the India map, when there).
    World units are 4K pixels at zoom 1 (the engine's), frame = 3840/zoom wide."""
    rnd = random.Random(seed)
    vertical = fmt == "short"
    segs = {s["id"]: s for s in timing["segments"]}
    n = len(script["lines"])
    keys = [k for k in sorted(meta) if k != "MAP"] or ["P01"]
    items, shots, cues = [], [], []
    # frame maths (engine: px per world unit = zoom * width / 3840). 9:16 at zoom 1.15 shows 3339 x 5937 world units;
    # the captions sit from 0.66 H down, so every print ends BOTTOM world units below the camera centre and the hook /
    # label text goes above the print (the top ~8% stays free for the like & subscribe sticker).
    # 16:9 (zoom 0.7 shows 5486 x 3086): the print sits left of centre, its words to its right (wide frames have room
    # beside the picture, not above it); captions at the bottom.
    PW = 2950 if vertical else 2500  # print width
    MAXH = 2300 if vertical else 1700  # print height cap
    ZOOM = 1.15 if vertical else 0.7
    BOTTOM = 840 if vertical else 790
    SIDEW = 1750  # 16:9: width of the words beside the print
    prev_pin = None
    clusters = []
    stamp_turn = 0
    for i, line in enumerate(script["lines"], 1):
        sg = segs[i]
        L, E = sg["start"], sg["end"]
        if vertical:
            cx = (-1 if i % 2 else 1) * 1700 + rnd.uniform(-250, 250)
            cy = (i - 1) * 5600 + rnd.uniform(-200, 200)
        else:
            cx = (i - 1) * 5200 + rnd.uniform(-200, 200)
            cy = (-1 if i % 2 else 1) * 1300 + rnd.uniform(-150, 150)
        use_map = bool(has_map and line.get("place") and map_point(line["place"]) and i not in (1, n))
        own = f"P{i:02d}"  # this line's own photo; a line without one borrows another (never the same twice running)
        key = "MAP" if use_map else (own if own in meta else keys[(i - 1) % len(keys)])
        m = meta.get(key) or {"w": 3, "h": 2}
        w = PW
        h = w * m["h"] / max(1, m["w"])
        if h > MAXH:
            w, h = MAXH * m["w"] / m["h"], MAXH
        rot = rnd.choice((-1, 1)) * rnd.uniform(1.2, 3.0)
        # the print ends BOTTOM below the camera centre (cy), so the captions never cover it; the hook / label above it
        py = cy + BOTTOM - h / 2
        t_in = -1.0 if i == 1 else L - 0.3
        items.append({"cls": "Print", "args": {"key": key, "x": cx, "y": py, "w": w, "rot": rot, "t_in": t_in}})
        top, bottom = py - h / 2, py + h / 2
        pin = (cx + math.sin(math.radians(rot)) * h / 2 * -1, top + 40)
        if prev_pin is not None:
            items.append({"cls": "StringLine", "args": {"a": prev_pin, "b": pin, "t_in": L - 0.55, "dur": 0.6, "persist": True}})
        prev_pin = pin
        hit = word_time(sg, line.get("key") or "")
        typed = (line.get("typed") or "").strip()
        maxw = 3000 if vertical else SIDEW
        side = [0.0]

        def put(rows, size, t_in_, style):
            """Words of this line: above the print (9:16) or beside it (16:9)."""
            look = {"bar": {"rgb": [20, 18, 16], "bar": [246, 206, 46], "bar_h": 0.95, "shadow": False, "grunge": False},
                    "plain": {"rgb": [246, 243, 236]},
                    "year": {"rgb": [246, 243, 236], "type_on": 0.45, "hit": 0.5}}[style]
            if vertical:
                for k, r_ in enumerate(rows):
                    items.append({"cls": "BigText", "args": {"text": r_, "x": cx, "y": top - 260 - (len(rows) - 1 - k) * size * 1.08,
                                                             "size": size, "t_in": t_in_, **look}})
                return
            tw = max(0.5 * size * len(r_) for r_ in rows)
            x = cx + w / 2 + 320 + tw / 2
            y0 = py - (len(rows) - 1) * size * 0.56 + size * 0.36
            for k, r_ in enumerate(rows):
                items.append({"cls": "BigText", "args": {"text": r_, "x": x, "y": y0 + k * size * 1.12, "size": size, "t_in": t_in_, **look}})
            side[0] = max(side[0], 320 + tw)

        if i == 1:  # the hook: big text over the most striking photo, there from the first frame
            rows = _wrap2(typed or line["text"].upper(), 14 if vertical else 12)
            size = min(_fit(r_, 470 if vertical else 420, maxw) for r_ in rows)
            put(rows, size, -1.0, "bar")
            items.append({"cls": "Stamp", "args": {"text": "TRUE STORY", "x": cx + w * 0.22, "y": bottom - 120,
                                                   "size": 230 if vertical else 170, "rot": -9, "t_in": max(0.6, hit)}})
            cues.append({"kind": "boom", "t": 0.02, "gain": 0.45})
        elif use_map:
            fx, fy = map_point(line["place"])
            mx, my = cx + (fx - 0.5) * w, py + (fy - 0.5) * h  # (rotation of a few degrees ignored for the pin: it moves with
            r = math.radians(rot)                              # the print, so turn the offset like the print)
            dx, dy = mx - cx, my - py
            mx, my = cx + dx * math.cos(r) - dy * math.sin(r), py + dx * math.sin(r) + dy * math.cos(r)
            k_pin, lsz = (2.2, 64) if vertical else (1.8, 60)
            # the engine's typewriter label (mono, tracking 0.14): about 0.74 em a letter; it must stay on the map
            lw = len(line["place"]) * lsz * k_pin * 0.74 + 60 * k_pin
            room_r, room_l = (1 - fx) * w, fx * w
            side_ = "right" if room_r >= lw or room_r >= room_l else "left"
            if max(room_r, room_l) < lw:  # a long name near the middle: smaller letters
                lsz = max(36, lsz * max(room_r, room_l) / lw)
            items.append({"cls": "MapPin", "args": {"x": mx, "y": my, "label": line["place"].upper(), "t_in": max(L + 0.15, word_time(sg, line["place"]) - 0.1
                                                    if line["place"].lower() in line["text"].lower() else L + 0.3),
                                                    "label_side": side_, "size": k_pin, "label_size": round(lsz)}})
            if typed and typed.upper() != line["place"].upper():
                put([typed], _fit(typed, 400 if vertical else 360, maxw), L + 0.1, "plain")
        elif line.get("year") and i != n:
            put([line["year"]], 900 if vertical else 620, max(L + 0.1, word_time(sg, line["year"]) - 0.15), "year")
        elif i == n:  # the call to action: a label, then the pull-back over the board
            rows = [typed or "COMMENT BELOW"] if vertical else _wrap2(typed or "COMMENT BELOW", 12)
            put(rows, min(_fit(r_, 440 if vertical else 380, maxw) for r_ in rows), L + 0.1, "bar")
        else:
            stamp_turn += 1
            if typed and stamp_turn % 2 == 1 and len(typed) <= 16:
                ssize = _fit(typed, 300 if vertical else 220, w * 0.8)
                items.append({"cls": "Stamp", "args": {"text": typed, "x": cx + rnd.uniform(-0.12, 0.12) * w, "y": bottom - ssize * 0.3,
                                                       "size": ssize, "rot": rnd.choice((-1, 1)) * rnd.uniform(5, 10), "t_in": hit - 0.05}})
            elif typed:
                rows = [typed] if vertical else _wrap2(typed, 12)
                put(rows, min(_fit(r_, 420 if vertical else 380, maxw) for r_ in rows), hit - 0.12, "bar")
        # camera (from the beat's "camera"): land just after the print appears, then move while the line is spoken
        ccx, ccy = cx + side[0] / 2, cy
        lean = rnd.uniform(-0.9, 0.9)
        radius = (2900 if vertical else 2600)
        z0, z1, drift = {"push": (0.98, 1.06, 90), "close": (1.02, 1.12, 60), "wide": (0.84, 0.9, 120),
                         "map": (0.95, 1.04, 70), "pan": (0.96, 1.02, 260)}.get(line.get("camera") or "push", (0.98, 1.07, 90))
        if i == 1:  # already moving at 0.0 s: the first second has a clear push-in (checked on the frames before upload)
            shots.append([0.0, ccx, ccy - 260, ZOOM * 0.94, lean, radius, 0.45])
            shots.append([max(E - 0.05, 1.2), ccx + 60, ccy + 40, ZOOM * 1.1, -lean, radius, 0.5])
        else:
            dx = drift if i % 2 else -drift
            shots.append([L + 0.12, ccx - dx / 2, ccy, ZOOM * z0, lean, radius, 0.5])
            shots.append([max(E - 0.05, L + 0.5), ccx + dx / 2, ccy + rnd.uniform(-60, 60), ZOOM * z1, -lean * 0.6, radius, 0.5])
        snd = line.get("sound")
        if snd and i > 1 and snd != "riser":  # the beat's sound cue on its key word (items add their own pops / stamps)
            cues.append({"kind": snd, "t": round(max(0.0, hit - 0.02), 3), "gain": 0.4 if snd == "boom" else 0.3})
        clusters.append((cx, py, h))
        if i == n - 1 and n >= 4:
            cues.append({"kind": "riser", "t": max(0.0, segs[n]["start"] - 1.2), "gain": 0.35, "dur": 1.1})
    # the final pull-back: the last two clusters together with the film's title above them (the payoff card,
    # the skill's "clean final silhouette"); the title sits in clear board, never over a photo
    last = clusters[-2:]
    fw, fh = timing["size_hint"] if "size_hint" in timing else ((3840, 6827) if vertical else (3840, 2160))
    end_t = segs[n]["end"] + 0.25
    title = re.sub(r"[^A-Za-z0-9 '&?!-]", "", script.get("title") or script.get("topic") or "").upper().strip()
    if not title or len(title) > 30:
        title = ((dish_of(script.get("topic", "")) or "food").upper() + " STORY")[:30]
    rows = _wrap2(title, 14 if vertical else 24)
    xs = [c[0] for c in last]
    left, right = min(xs) - PW * 0.62, max(xs) + PW * 0.62
    top_c = min(c[1] - c[2] / 2 for c in last) - 1250  # above the upper cluster's own label (a year is 900 tall)
    bottom_c = max(c[1] + c[2] / 2 for c in last) + 300
    size = min(_fit(r, 700 if vertical else 520, (right - left) * 0.9) for r in rows)
    title_top = top_c - size * 1.15 * len(rows) - 150
    span_w, span_h = (right - left) * 1.08, (bottom_c - title_top) * 1.1
    zfin = max(0.12, min(0.6, fw / span_w, fh / span_h))
    mx, my = (left + right) / 2, (title_top + bottom_c) / 2
    for k, r in enumerate(rows):
        items.append({"cls": "BigText", "args": {"text": r, "x": mx, "y": title_top + size * (1 + 1.12 * k), "size": size,
                                                 "t_in": end_t, "rgb": [20, 18, 16], "bar": [246, 206, 46], "bar_h": 0.95,
                                                 "shadow": False, "grunge": False, "z": 90}})
    cues.append({"kind": "impact", "t": round(end_t, 3), "gain": 0.4})
    total = timing["total_duration"]
    shots.append([max(total - 1.1, shots[-1][0] + 0.8), mx, my, zfin, 0.0, 30000, 0.12])  # payoff: the wide composition
    shots.append([total + 0.01, mx, my, zfin * 0.97, 0.0, 30000, 0.12])  # ...held (drifting) to the end
    return {"look": "wall", "fps": 30, "fade_in": 0.0, "fade_out": 0.8, "fmt": fmt, "items": items, "shots": shots,
            "cues": cues, "room_tone": [[0.0, total]], "final_hold": [round(segs[n]["end"], 3), total]}


# ---------------------------------------------------------------- watchability (the loop, the first second)
LOOP_TAIL = {"en": "And next time someone asks you, just tell them...",
             "hinglish": "Aur agli baar koi pooche, toh batana...",
             "hi": "और अगली बार कोई पूछे, तो बताना..."}
LOOP_RE = re.compile(r"(\.\.\.|…)\s*$")
OPEN_RE = re.compile(r"\?|क्या|कभी|असल में|नहीं|सच में|did you know|what if|why|how|never|not", re.I)


def ensure_loop(script: dict) -> dict:
    """The last line leads back into the first, so the Short loops: it ends with a lead-in ("...tell them...") that the
    opening question answers when the video starts again."""
    lines = script.get("lines") or []
    if lines and not LOOP_RE.search(lines[-1]["text"]):
        tail = LOOP_TAIL.get(script.get("lang") or "en", LOOP_TAIL["en"])
        lines[-1] = {**lines[-1], "text": lines[-1]["text"].rstrip() + " " + tail, "loop": True}
    return script


def watch_check(script: dict, timing: dict | None = None, cuts: list[float] | None = None, fade_out: float = 0.0) -> list[dict]:
    """The "interesting to watch" check (earlier story videos were swiped away at once; Shorts that loop were watched
    past 100%). Each rule: {"rule", "ok", "why"}. cuts = times the picture changes (shots, words appearing)."""
    lines = script.get("lines") or []
    first = lines[0]["text"] if lines else ""
    beats = [x.get("beat") for x in lines]
    out = [{"rule": "first second: a question or a surprising claim", "ok": bool(OPEN_RE.search(first)) and len(first.split()) <= 18,
            "why": first[:80]}]
    pay = [i for i, b in enumerate(beats) if b == "payoff"]
    out.append({"rule": "the answer is held back until near the end", "ok": bool(pay) and min(pay) >= len(lines) - 3,
                "why": f"payoff at line {min(pay) + 1 if pay else '-'} of {len(lines)}"})
    out.append({"rule": "the last line leads back into the first (loop)", "ok": bool(lines) and bool(LOOP_RE.search(lines[-1]["text"])),
                "why": (lines[-1]["text"][-40:] if lines else "")})
    out.append({"rule": "no fade to black at the end", "ok": fade_out <= 0.05, "why": f"fade {fade_out:.1f} s"})
    if timing is not None:
        out.append({"rule": "starts at once (no slow intro)", "ok": timing["segments"][0]["start"] <= 0.3,
                    "why": f"voice at {timing['segments'][0]['start']:.2f} s"})
    if cuts is not None and timing is not None:
        ts = sorted({0.0, *[round(c, 2) for c in cuts], timing["total_duration"]})
        gap = max((b - a for a, b in zip(ts, ts[1:])), default=0.0)
        out.append({"rule": "the picture changes at least every 3 seconds", "ok": gap <= 3.05, "why": f"longest still stretch {gap:.1f} s"})
    return out


# ---------------------------------------------------------------- the footage film (real camera video underneath)
def footage_plan(script: dict, timing: dict, fmt: str, has_map: bool = False) -> dict:
    """What is drawn over the real footage, in screen fractions (x, y of the centre; size = text height as a share of
    the frame height). Kinds: hook (big words from frame 0), label (highlighter words on the key word), year, map (an
    India map card with a pin on the spoken place), title (the payoff card over the final hold). Captions are drawn by
    the renderer from the timing. Pure: the helper's film_render.py --footage turns it into pixels."""
    vertical = fmt == "short"
    segs = {s["id"]: s for s in timing["segments"]}
    n = len(script["lines"])
    items, cues = [], [{"kind": "boom", "t": 0.02, "gain": 0.45}]
    top = 0.17 if vertical else 0.14  # under the like & subscribe sticker
    for i, line in enumerate(script["lines"], 1):
        sg = segs[i]
        L, E = sg["start"], sg["end"]
        hit = word_time(sg, line.get("key") or "")
        typed = (line.get("typed") or "").strip()
        if i > 1:
            cues.append({"kind": "whoosh", "t": round(max(0.0, L - 0.25), 3), "gain": 0.35})  # every cut
        if i == 1:
            rows = _wrap2(typed or line["text"], 12 if vertical else 22)
            items.append({"kind": "hook", "rows": rows, "t_in": 0.0, "t_out": E + 0.15, "x": 0.5, "y": top + 0.05,
                          "size": 0.062 if vertical else 0.085})
            continue
        if line.get("place") and has_map and map_point(line["place"]) and i != n:
            fx, fy = map_point(line["place"])
            items.append({"kind": "map", "place": line["place"], "fx": fx, "fy": fy, "t_in": L + 0.1, "t_out": E + 0.2,
                          "pin_t": word_time(sg, line["place"]) if line["place"].lower() in line["text"].lower() else L + 0.4,
                          "x": 0.74 if vertical else 0.84, "y": top + 0.12, "w": 0.4 if vertical else 0.22})
        if line.get("year") and i != n:
            items.append({"kind": "year", "rows": [line["year"]], "t_in": max(L, word_time(sg, line["year"]) - 0.15),
                          "t_out": E + 0.2, "x": 0.5, "y": top + 0.06, "size": 0.085 if vertical else 0.12})
            cues.append({"kind": "impact", "t": round(max(L, word_time(sg, line["year"]) - 0.1), 3), "gain": 0.45})
        elif typed:
            items.append({"kind": "label", "rows": [typed], "t_in": max(L, hit - 0.12), "t_out": E + 0.2, "x": 0.5,
                          "y": top + (0.3 if (line.get("place") and has_map) else 0.05), "size": 0.05 if vertical else 0.07})
            cues.append({"kind": "marker", "t": round(max(L, hit - 0.12), 3), "gain": 0.3})
    total = timing["total_duration"]
    title = (script.get("title") or script.get("topic") or "").strip()
    end_t = segs[n]["end"] + 0.2
    items.append({"kind": "title", "rows": _wrap2(title[:40], 14 if vertical else 26), "t_in": end_t, "t_out": total + 1,
                  "x": 0.5, "y": 0.42, "size": 0.06 if vertical else 0.08})
    cues.append({"kind": "impact", "t": round(end_t, 3), "gain": 0.4})
    if n >= 4:
        cues.append({"kind": "riser", "t": round(max(0.0, segs[n]["start"] - 1.2), 3), "gain": 0.3, "dur": 1.1})
    return {"fmt": fmt, "items": items, "cues": sorted(cues, key=lambda c: c["t"]), "total": total,
            "final_hold": [round(segs[n]["end"], 3), total]}


# ---------------------------------------------------------------- the channel's blocked words (helper side, pure)
def blocked_in(text: str, words: str) -> str:
    """The blocked phrase (comma-separated, as the Super Admin typed them: niche_guard) found in a Commons file title,
    '' = none. Whole words in order, lower case, only a plural s on the last word let through (niche_guard.blocked_hit's
    rule, without the database: the helper has none)."""
    toks = re.findall(r"[^\W_]+", str(text or "").lower())
    for part in re.split(r"[,;\n]+", str(words or "")):
        ph = re.findall(r"[^\W_]+", part.lower())
        if not ph:
            continue
        n = len(ph)
        for i in range(len(toks) - n + 1):
            last = toks[i + n - 1]
            if toks[i:i + n - 1] == ph[:-1] and (last == ph[-1] or (ph[-1].isascii() and last == ph[-1] + "s")):
                return " ".join(part.split())
    return ""


# ---------------------------------------------------------------- the dish on screen
DISH_FLOOR = 0.4  # at least 40% of a film's running time shows the finished dish (real footage; the hook photo counts)
HOOK_PHOTO_S = 2.6  # the longest first shot: what a dish photo with a push-in can give when no dish footage exists


def dish_enough(dish_video_s: float, est_total: float, hook_photo: bool) -> dict:
    """Before anything is made: can the sources show the finished dish for DISH_FLOOR of the film? dish_video_s =
    seconds of footage judged to show it (worker/dish_look.py), est_total = the film's estimated length, hook_photo = a
    free photo of the finished dish exists for the first shot. -> {"ok", "have", "need", "first"}."""
    need = round(DISH_FLOOR * max(1.0, est_total), 1)
    first = "video" if dish_video_s >= 2.0 else "photo" if hook_photo else None
    have = dish_video_s + (HOOK_PHOTO_S if first == "photo" else 0.0)
    return {"ok": bool(first) and have >= need, "have": round(have, 1), "need": need, "first": first}


def no_footage_note(dish: str, chk: dict, next_topic: str | None = None) -> str:
    """The card's words when a film is not made for want of footage of its dish (the helper's error text too)."""
    what = dish or "this dish"
    out = (f"Not enough footage of {what}: {chk.get('have', 0):.0f} s of the finished dish found, {chk.get('need', 0):.0f} s needed"
           + ("" if chk.get("first") else " (nothing to open the film with)") + ".")
    return out + (f" Next topic: {next_topic}." if next_topic else "")


NO_FOOTAGE = "Not enough footage of"


def dish_share(shots: list[dict]) -> float:
    """Share of the film's running time that shows the finished dish (shots marked look "dish")."""
    tot = sum(float(s.get("dur") or 0) for s in shots)
    return round(sum(float(s.get("dur") or 0) for s in shots if s.get("look") == "dish") / tot, 3) if tot > 0 else 0.0


def assign_footage(timing: dict, sources: list[dict], min_seg: float = 1.2, max_shot: float = 0.0) -> list[dict]:
    """Which footage plays under each line: sources = [{"id", "dur", "dish_match", "kind": "video"|"photo", "look"}].
    Without "look" (older helpers): videos first (the dish's own footage first), photos for what they cannot cover.
    With "look" ("dish" = the finished dish is on screen, else "other"): the FIRST shot shows the finished dish (dish
    footage, else a dish photo with a slow push-in, never a preparation shot), then dish and other footage take turns
    (the last shot shows the dish again), photos only for gaps; dish photos only ever open the film.
    -> [{"line", "src", "start", "dur", "kind", "loop", "look", "push"}]."""
    segs = timing["segments"]
    n = len(segs)
    spans = []
    for k, s in enumerate(segs):
        a = 0.0 if k == 0 else s["start"] - 0.12
        b = timing["total_duration"] if k == n - 1 else segs[k + 1]["start"] - 0.12
        spans.append((s["id"], round(a, 3), round(max(b - a, min_seg), 3)))
    if max_shot > 0:  # a cut at least every max_shot seconds (the picture changes every 2-3 s)
        split = []
        for line, a, d in spans:
            k = max(1, math.ceil(d / max_shot - 1e-6))
            split += [(line, round(a + d * j / k, 3), round(d / k, 3)) for j in range(k)]
        spans = split
    looked = any("look" in x for x in sources)
    vids = sorted([x for x in sources if x.get("kind") == "video" and (x.get("dur") or 0) >= min_seg],
                  key=lambda x: (not x.get("dish_match"),  # the surest dish first: look score x stretch length (10 s = sure)
                                 -float(x.get("score") or 0) * min(1.0, float(x.get("run_s") or 10.0) / 10.0), -float(x.get("dur") or 0)))
    if looked:
        pools = {"dish": [x for x in vids if x.get("look") == "dish"], "other": [x for x in vids if x.get("look") != "dish"]}
    else:
        pools = {"dish": vids, "other": []}
    photos = [x for x in sources if x.get("kind") == "photo" and not (looked and x.get("look") == "dish")]
    dish_photos = [x for x in sources if looked and x.get("kind") == "photo" and x.get("look") == "dish"]
    left = {x["id"]: float(x["dur"]) for x in vids}
    used_at = {x["id"]: 0.0 for x in vids}
    out, last, pi = [], None, 0

    uses = {x["id"]: 0 for x in vids}

    def take(pool, d):
        # the next video with enough left, never the same one twice running when another fits; with looks, the
        # least-used one first (every stretch of the dish and every clip takes its turn: variety, not one shot repeated)
        pool = sorted(pool, key=lambda x: uses[x["id"]]) if looked else pool
        for x in pool:
            if left[x["id"]] >= d and x["id"] != last:
                return x
        x = next((x for x in pool if left[x["id"]] >= d), None)
        return x or next((x for x in pool if left[x["id"]] >= max(min_seg, d * 0.6) and x["id"] != last), None)

    for j, (line, a, d) in enumerate(spans):
        want = ("dish", "other") if (not looked or j == 0 or j == len(spans) - 1 or j % 2 == 0) else ("other", "dish")
        pick = None
        if j == 0 and looked:
            pick = take(pools["dish"], d)
            if pick is None and dish_photos:  # no footage of the finished dish: its photo opens the film, slowly pushing in
                ph = dish_photos[0]
                out.append({"line": line, "src": ph["id"], "start": 0.0, "dur": round(d, 3), "kind": "photo", "loop": False,
                            "look": "dish", "push": True})
                last = ph["id"]
                continue
        if pick is None:
            for w in want:
                pick = take(pools[w], d)
                if pick is not None:
                    break
        if pick is not None:
            got = min(d, left[pick["id"]])
            out.append({"line": line, "src": pick["id"], "start": round(used_at[pick["id"]], 3), "dur": round(d, 3),
                        "kind": "video", "loop": got < d, "look": "dish" if (pick.get("look") == "dish" or not looked) else "other",
                        "push": False})
            used_at[pick["id"]] += got
            left[pick["id"]] -= got
            uses[pick["id"]] += 1
            last = pick["id"]
        elif photos:
            ph = photos[pi % len(photos)]
            pi += 1
            out.append({"line": line, "src": ph["id"], "start": 0.0, "dur": round(d, 3), "kind": "photo", "loop": False,
                        "look": "other", "push": False})
            last = ph["id"]
        else:
            out.append({"line": line, "src": None, "start": 0.0, "dur": round(d, 3), "kind": "none", "loop": False,
                        "look": "other", "push": False})
    return out


# ---------------------------------------------------------------- automatic review (the skill's section 9, cheap checks)
def review(script: dict, timing: dict, opener_change: float | None, end_hold: float | None, last_structure: str | None,
           black: float | None = None) -> list[str]:
    """Problems found on the draft (empty = fine): an empty opener (the first second barely changes), no final hold
    after the last line (the ending does not resolve), the same structure as the film before, a payoff missing, a black
    picture. opener_change: mean absolute pixel change between the frames at 0.0 s and 1.0 s (0-255)."""
    probs = []
    if opener_change is not None and opener_change < 4.0:
        probs.append(f"empty opener: the first second barely changes ({opener_change:.1f})")
    if end_hold is not None and end_hold < 1.8:
        probs.append(f"the ending does not resolve: only {end_hold:.1f} s after the last line")
    if last_structure and script.get("structure") == last_structure:
        probs.append(f"the same story structure as the last film ({last_structure})")
    beats = [x.get("beat") for x in script.get("lines") or []]
    if not story_order_ok(beats):
        probs.append("the story beats are not in order (hook, obstacle, response, payoff, coda)")
    if black is not None and black > 0.5:
        probs.append(f"{round(black * 100)}% of the checked frames are black")
    return probs


# ---------------------------------------------------------------- the free "story + prompts" export
STYLE_LOCK_OPEN = ("CRITICAL STYLE LOCK: animate the supplied image's painted visual language throughout. A moving 2D digital "
                   "painting: broad irregular color planes, visible rough brush marks, ragged painted edges, simplified shadow "
                   "shapes, loose background detail. Food, steam and spices remain bold brush shapes. Preserve the reference "
                   "palette and lighting. Never convert it to photorealism, glossy CGI, smooth plastic surfaces or clean "
                   "vector/anime outlines. Do not restyle.")
STYLE_LOCK_CLOSE = ("From first frame to last, the same painted world and rough edges remain visible. No new captions or "
                    "watermarks. No shift to realism or glossy 3D.")


def _ts(x: float) -> str:
    return f"{x:.1f}s"


def story_export(script: dict, timing: dict | None, fmt: str, prompts: bool = True) -> dict:
    """The beat table (place / what the camera shows / continuing state / sound for every beat) and, optionally,
    painterly image + image-to-video prompts in the "animated short film" format (style locks, timestamped causal
    beats) for the owner to paste into any free tool himself. Text only: nothing is sent anywhere."""
    lines = script.get("lines") or []
    segs = (timing or {}).get("segments") or []
    total = (timing or {}).get("total_duration") or FORMATS[fmt]["est"]
    rows = []
    for i, x in enumerate(lines):
        s0 = segs[i]["start"] if i < len(segs) else total * i / max(1, len(lines))
        s1 = segs[i]["end"] if i < len(segs) else total * (i + 1) / max(1, len(lines))
        rows.append({"t0": round(s0, 1), "t1": round(s1, 1), "beat": x.get("beat", ""), "text": x.get("text", ""),
                     "place": x.get("place") or "-", "camera": x.get("shows") or x.get("camera", ""),
                     "state": x.get("state", ""), "sound": x.get("sound", "")})
    table = ["| Seconds | Beat | Narration | Place | Camera shows | Continuing state | Sound |", "|---|---|---|---|---|---|---|"]
    table += [f"| {r['t0']}-{r['t1']} | {r['beat']} | {r['text']} | {r['place']} | {r['camera']} | {r['state']} | {r['sound']} |"
              for r in rows]
    out = {"title": script.get("title", ""), "story": script.get("story", ""), "structure": script.get("structure", ""),
           "structure_name": (STRUCTURES.get(script.get("structure") or "") or {}).get("name", ""), "beats": rows,
           "table": "\n".join(table)}
    if not prompts:
        return out
    aspect = FORMATS[fmt]["aspect"]
    dish = dish_of(script.get("topic", "")) or "the dish"
    plates = [f"Painterly 2D digital painting, {aspect}, broad brush strokes, warm Indian street-food light: a hero plate of "
              f"{dish} on a worn wooden table, steam as bold brush shapes. No text, no watermark."]
    for r, x in zip(rows, lines):
        if x.get("place"):
            plates.append(f"Painterly 2D digital painting, {aspect}, same palette: {x['place']}, India, a street-food scene "
                          f"connected to {dish}. No text, no watermark.")
    beats = [f"{_ts(r['t0'] if k else 0.0)}-{_ts(r['t1'])}: {r['camera']}; {r['text']} (state: {r['state']}; sound: {r['sound']})"
             for k, r in enumerate(rows)]
    if rows:
        beats.append(f"{_ts(rows[-1]['t1'])}-{_ts(total)}: visible payoff, then the final wide composition, held.")
    master = "\n".join([STYLE_LOCK_OPEN,
                        "Reference 1: the hero plate (identity of the dish and the palette).",
                        "Exact first frame: the hero plate, camera already moving at 0.0s (no slow empty opening).",
                        f"Story goal: {script.get('story', '')}",
                        "Editing: motivated cuts, screen direction kept.",
                        *beats,
                        "Continuity: the same dish, the same table and lighting in every shot; nothing appears from nowhere.",
                        "Audio: silent picture (the narration and effects are mixed separately).",
                        STYLE_LOCK_CLOSE])
    out["prompts"] = {"plates": plates, "master": master,
                      "settings": {"Type": "image, then image-to-video", "Aspect": aspect, "Duration": f"{round(total)} s",
                                   "References": "the plates above, in this order", "Model": "any free tool you like"}}
    return out


# ---------------------------------------------------------------- credits
def credits_md(photos: list[dict], voice: str = "") -> str:
    rows = [f"| {p['id']} | {p.get('what', '')} | {p.get('credit', '')} | {p.get('license', '')} | {p.get('source', '')} |"
            for p in photos]
    said = ("OmniVoice (k2-fsa, CC-BY-NC weights; the owner's own saved voice, non-commercial use)" if str(voice).startswith("omni:")
            else "Microsoft Edge neural text-to-speech")
    return ("# Footage and image credits\n\n| ID | What | Credit | Licence | Source |\n|---|---|---|---|---|\n" + "\n".join(rows) + "\n\n"
            f"Voice: {said}. Sound effects: synthesised in code (no samples). "
            "Film engine: cinematic-skill by exploraX (MIT).\n")


def description_credits(photos: list[dict], limit: int = 2400) -> str:
    """The photo credits for the YouTube description: one line per image (credit, licence, source page)."""
    out = ["Footage and photo credits (free licences, or the creator's permission):"]
    for p in photos:
        line = f"- {p.get('what') or p['id']}: {p.get('credit') or 'unknown author'}, {p.get('license') or ''} — {p.get('source') or ''}"
        if sum(len(x) + 1 for x in out) + len(line) > limit:
            out.append("- (more in the pinned comment)")
            break
        out.append(line.strip())
    return "\n".join(out)
