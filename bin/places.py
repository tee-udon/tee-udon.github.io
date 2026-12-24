"""Work out where a photo's caption is, and whether it has a slip in it.

Used by photo_desk.py. San Francisco streets come from sf_streets.json, the
city's own map; everything else asks OpenStreetMap search services.
"""
import difflib
import functools
import json
import math
import os
import re
import threading
import time
import unicodedata
import urllib.request
from urllib.parse import urlencode


class DeskError(Exception):
    """A problem to show the user as is."""


def caption_parts(place):
    return [part.strip() for part in place.split(",") if part.strip()]


def plain(name):
    """A name reduced to what matters when comparing: no case, dashes or quotes."""
    name = unicodedata.normalize("NFKD", name).casefold()
    return " ".join(re.sub(r"[^\w\s,&/]|_", " ", re.sub(r"['\u2019]|[\u0300-\u036f]", "", name)).split())


def around(place, pins):
    """Middle of the pinned places whose captions end like this one, or None."""
    parts = caption_parts(place)
    for start in range(1, len(parts)):
        near = [pin for other, pin in pins.items() if pin and other != place
                and caption_parts(other)[-len(parts[start:]):] == parts[start:]]
        if near:
            return {k: sorted(pin[k] for pin in near)[len(near) // 2]
                    for k in ("lat", "lng")}
    return None


lookup_lock = threading.Lock()
HOME_WORDS = re.compile(r"\b(apartments?|residences?|dorm(itory)?|condos?|housing|my (home|house|place))\b", re.I)
HOMES = {"apartments", "residential", "house", "dormitory", "detached", "terrace"}


STREET_ENDINGS = {"st": "street", "ave": "avenue", "av": "avenue", "blvd": "boulevard",
                  "rd": "road", "dr": "drive", "ln": "lane", "ct": "court",
                  "pl": "place", "ter": "terrace", "hwy": "highway", "sq": "square",
                  "pkwy": "parkway", "aly": "alley", "wy": "way", "cir": "circle"}
ENDINGS = set(STREET_ENDINGS) | set(STREET_ENDINGS.values())
OVERPASS = ("https://overpass-api.de/api/interpreter",
            "https://overpass.private.coffee/api/interpreter")


def street(text):
    """("grant", "avenue") for "Grant Ave"; the ending is "" if there is none."""
    words = re.sub(r"[.'\u2019]", "", text.lower()).split()
    if words:  # "48 Ave" is 48th Avenue
        words[0] = re.sub(r"^(\d+)(st|nd|rd|th)$", r"\1", words[0])
    if len(words) > 1 and words[-1] in ENDINGS:
        return " ".join(words[:-1]), STREET_ENDINGS.get(words[-1], words[-1])
    return " ".join(words), ""


def corner(text):
    """The two streets in "Market St and Grove St", or None if it isn't a corner."""
    halves = re.split(r"\s+(?:and|at)\s+|\s*[&/@]\s*", text.strip(), flags=re.I)
    if len(halves) != 2 or not all(halves):
        return None
    pair = [street(h) for h in halves]
    return pair if pair[0][1] or pair[1][1] else None


def metres(a, b):
    return math.hypot((a[0] - b[0]) * 111_320,
                      (a[1] - b[1]) * 111_320 * math.cos(math.radians(a[0])))


SF_STREETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sf_streets.json")
AREA_NAMES = {"soma": "south of market", "fidi": "financial district",
              "the haight": "haight ashbury", "the sunset": "sunset",
              "the richmond": "richmond"}


@functools.cache
def sf_streets():
    """The city's own street map: exact, instant, and no request to anyone."""
    with open(SF_STREETS, encoding="utf-8") as fh:
        return json.load(fh)


def in_sf(spot):
    return bool(spot) and 37.70 < spot["lat"] < 37.84 and -122.52 < spot["lng"] < -122.35


def sf_area(text):
    """The numbers of the city's areas that a neighborhood name refers to."""
    name, _, city = text.partition(",")
    if city.strip().lower() not in ("", "san francisco", "sf", "ca", "california",
                                    "san francisco, ca", "san francisco, california"):
        return set()  # Chinatown, Washington DC
    name = " ".join(name.lower().replace("-", " ").split())
    name = AREA_NAMES.get(name, name)
    name = re.sub(r"^the | (district|neighborhood)$", "", name)
    if name in ("", "sf", "san francisco"):  # the whole city, not an area of it
        return set()
    areas = sf_streets()["areas"]
    exact = {i for i, area in enumerate(areas) if area == name}
    return exact or {i for i, area in enumerate(areas)
                     if re.search(rf"\b{re.escape(name)}\b", area)}


def middle_of(points):
    return {"lat": sum(p[0] for p in points) / len(points),
            "lng": sum(p[1] for p in points) / len(points)}


def sf_points(name, areas=None):
    """{full street name: its corners} for streets called `name` in the city."""
    data, points = sf_streets(), {}
    numbers = {i: full for i, full in enumerate(data["streets"])
               if street(full)[0] == name}
    for lat, lng, streets, inside in data["nodes"]:
        if areas is None or areas & set(inside):
            for i in numbers.keys() & set(streets):
                points.setdefault(numbers[i], []).append((lat, lng))
    return points


def sf_street(text, areas):
    """(pin, name) for the middle of a street's stretch in a neighborhood."""
    name, ending = street(text)
    points = sf_points(name, areas)
    points = {k: v for k, v in points.items() if street(k)[1] == ending} or points
    if not points:
        return None, ""
    full, corners = max(points.items(), key=lambda x: len(x[1]))
    middle = middle_of(corners)
    lat, lng = min(corners, key=lambda p: metres(p, (middle["lat"], middle["lng"])))
    return clean_pin({"lat": lat, "lng": lng}), f"the middle of {full} in that area"


def find_corner(pair, near):
    """(pin, name) where two streets meet, closest to `near`, or (None, "")."""
    if in_sf(near):
        return crossing(pair, [sf_points(name) for name, _ in pair], near)
    box = f"{near['lat'] - .05},{near['lng'] - .06},{near['lat'] + .05},{near['lng'] + .06}"
    wanted = "".join(
        'way["highway"]["name"~"^%s( |$)",i](%s);' % (
            re.sub(r"^(\d+)", r"\1(st|nd|rd|th)?", re.sub(r"[^\w '-]", ".", name)),
            box) for name, _ in pair)
    query = f"[out:json][timeout:12];({wanted});out tags geom;"
    for server in OVERPASS:
        request = urllib.request.Request(server, urlencode({"data": query}).encode(),
                                         {"User-Agent": "photo-desk/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                found = json.load(response)
            if not found.get("remark"):  # set when the server gave up part way
                break
        except (OSError, ValueError):
            pass
    else:
        raise DeskError("Couldn't look up that corner just now. Try again in a "
                        "minute, or click the map to place the pin.")
    streets = []
    for name, _ in pair:
        points = {}  # the street's full name -> its points
        for way in found["elements"]:
            full = way["tags"]["name"]
            if street(full)[0] == name:
                points.setdefault(full, []).extend(
                    (p["lat"], p["lon"]) for p in way["geometry"])
        streets.append(points)
    return crossing(pair, streets, near)


def crossing(pair, streets, near):
    """The meeting point closest to `near`, given {name: points} for each street."""
    streets = [({k: v for k, v in points.items() if ending and street(k)[1] == ending},
                points) for (_, ending), points in zip(pair, streets)]
    centre = (near["lat"], near["lng"])
    # the endings as typed first, then any ending: "Jackson Ave" for Jackson Street
    for a, b in ((0, 0), (0, 1), (1, 0), (1, 1)):
        best = None
        for one, ones in streets[0][a].items():
            for two, twos in streets[1][b].items():
                if one == two:
                    continue
                shared = set(ones) & set(twos)
                if not shared:  # they meet across a wide road or a plaza
                    gap, p, q = min((metres(p, q), p, q) for p in ones for q in twos)
                    shared = {((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)} if gap < 45 else ()
                if shared:
                    closest = min(shared, key=lambda p: metres(p, centre))
                    # a divided road crosses more than once: use the middle
                    group = [p for p in shared if metres(p, closest) < 60]
                    spot = tuple(sum(axis) / len(group) for axis in zip(*group))
                    away = metres(spot, centre)
                    if not best or away < best[0]:
                        best = (away, spot, f"{one} and {two}")
        if best:
            return clean_pin({"lat": best[1][0], "lng": best[1][1]}), best[2]
    return None, ""


def search(query, near=None):
    """OpenStreetMap's matches for a name, best first. One request a second."""
    params = {"q": query, "format": "jsonv2", "limit": 20}
    if near:
        west, east = near["lng"] - .06, near["lng"] + .06
        params.update(viewbox=f"{west},{near['lat'] + .05},{east},{near['lat'] - .05}",
                      bounded=1)
    request = urllib.request.Request(
        "https://nominatim.openstreetmap.org/search?" + urlencode(params),
        headers={"User-Agent": "photo-desk/1.0"})
    with lookup_lock:
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.load(response)
        except (OSError, ValueError):
            raise DeskError("Couldn't reach OpenStreetMap to look this up. "
                            "You can still click the map to place the pin.")
        finally:
            time.sleep(1)


def spot_of(match):
    return float(match["lat"]), float(match["lon"])


def area_spot(name, kinds=None):
    """Where a neighborhood or city is, or None."""
    found = [f for f in search(name) if not kinds or f.get("category") in kinds]
    return clean_pin({"lat": found[0]["lat"], "lng": found[0]["lon"]}) if found else None


def named(query, near=None):
    """Up to three places a name could mean, as [{pin, name, home}].

    One answer means there is no real doubt about it.
    """
    found = search(query, near)
    if not found:
        return []
    first = query.split(",")[0]
    if found[0].get("category") == "highway" and street(first)[1]:
        # a street comes back in many pieces: use the one nearest `near` or the middle
        pieces = [f for f in found if f.get("category") == "highway"
                  and f.get("name") == found[0].get("name")]
        middle = ((near["lat"], near["lng"]) if near else tuple(
            sorted(axis)[len(axis) // 2] for axis in zip(*map(spot_of, pieces))))
        found = [min(pieces, key=lambda f: metres(spot_of(f), middle))]
    else:
        wanted = plain(first)
        named_so = [f for f in found if plain(f.get("name") or "") == wanted]
        holding = [f for f in found
                   if set(wanted.split()) <= set(plain(f.get("name") or "").split())]
        found = named_so or holding or found[:1]
    apart = []
    for f in found:
        if all(metres(spot_of(f), spot_of(other)) > 250 for other in apart):
            apart.append(f)
    if len(apart) > 1 and (float(apart[0].get("importance") or 0)
                           - float(apart[1].get("importance") or 0)) > .12:
        apart = apart[:1]  # far better known than the others
    return [{"pin": clean_pin({"lat": f["lat"], "lng": f["lon"]}),
             "name": ", ".join(f["display_name"].split(", ")[:4]),
             "home": bool(HOME_WORDS.search(query)) or f.get("category") == "building" and f.get("type") in HOMES
             or (f.get("category"), f.get("type")) in (("place", "house"),
                                                       ("landuse", "residential"))}
            for f in apart[:3]]


def clean_pin(pin):
    """{lat, lng} rounded to about a metre, or {} for a place kept off the map."""
    if not pin:
        return {}
    try:
        lat, lng = float(pin["lat"]), float(pin["lng"])
    except (KeyError, TypeError, ValueError):
        raise DeskError("That map position isn't valid.")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise DeskError("That map position isn't valid.")
    return {"lat": round(lat, 5), "lng": round(lng, 5)}


# ---- slips and repeats ------------------------------------------------------

def restyle(typed, full):
    """`typed` with its ending put right: "Jackson Ave" -> "Jackson St"."""
    words, real = typed.split(), full.split()
    if words[0].isdigit() and real[0].lower().startswith(words[0]):
        words[0] = real[0]  # "48 Ave" -> "48th Ave"
    name, ending = street(typed)
    if street(full)[0] != name:  # a misspelled name
        words = real[:-1] + words[-1:] if ending else real[:-1] or real
    right = street(full)[1]
    if ending and right and ending != right:
        short = words[-1].lower().rstrip(".") in STREET_ENDINGS
        words[-1] = next((k for k, v in STREET_ENDINGS.items() if v == right),
                         right).capitalize() if short else right.capitalize()
    return " ".join(words)


def ordinal(number):
    tail = "th" if 10 <= number % 100 <= 20 else \
        {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{tail}"


def normal(place):
    """A caption reduced so that two ways of writing one place come out equal."""
    out = []
    for i, part in enumerate(caption_parts(place)):
        pair = corner(part) if i == 0 else None
        if pair:
            out.append(" and ".join(sorted(plain(name) for name, _ in pair)))
            continue
        words = plain(part).replace("&", " and ").split()
        words = [STREET_ENDINGS.get(w, w) if n else w for n, w in enumerate(words)]
        words = [re.sub(r"^(\d+)(st|nd|rd|th)$", r"\1", w) for w in words]
        if words and words[0] == "the":
            words = words[1:]
        if i and len(words) > 1 and words[-1] in ("district", "neighborhood"):
            words = words[:-1]
        out.append(" ".join(words))
    return " ".join(out)


def alike(a, b):
    """Whether two normal() captions differ only by a likely misspelling."""
    one, two = a.split(), b.split()
    if len(one) != len(two):
        return False
    changed = [(x, y) for x, y in zip(one, two) if x != y]
    return len(changed) == 1 and all(misspelled(x, y) for x, y in changed)


def misspelled(word, right):
    return (min(len(word), len(right)) >= 5 and word[0] == right[0]
            and word.isalpha() and right.isalpha()
            and word.rstrip("s") != right.rstrip("s")
            and difflib.SequenceMatcher(None, word, right).ratio() >= .86)


def same_place(place, others):
    """A caption in `others` (most used first) that is this place, or None."""
    mine = normal(place)
    forms = [(other, normal(other)) for other in others if other != place]
    return next((o for o, form in forms if form == mine), None) or \
        next((o for o, form in forms if alike(mine, form)), None)


@functools.cache
def street_words():
    data = sf_streets()
    return {w for name in data["streets"] + data["areas"] for w in plain(name).split()}


def spelling(place, others):
    """`place` with misspelled words and endings like "21th" put right."""
    seen = {}
    for other in others:
        if other != place:
            for word in set(re.findall(r"[^\W\d_]+", other)):
                seen.setdefault(plain(word), []).append(word)
    common = {k for k, v in seen.items() if len(v) > 1}
    known = common | street_words()
    # "Mount Pleasant St NW, Mount Pleasnt" shows the right spelling itself
    own = {plain(w): w for w in re.findall(r"[^\W\d_]+", place) if plain(w) in known}

    def fix(match):
        word, key = match[0], plain(match[0])
        if key in known or len(key) < 5:
            return word
        close = [w for w in difflib.get_close_matches(key, common | own.keys(), 3, .86)
                 if misspelled(key, w)]
        return (own.get(close[0]) or seen[close[0]][0]) if close else word

    fixed = re.sub(r"\b(\d+)(st|nd|rd|th)\b",
                   lambda m: ordinal(int(m[1])), place)
    return re.sub(r"[^\W\d_]+", fix, fixed)


def street_slip(place):
    """(corrected caption, pin) for a San Francisco corner or street, offline."""
    first, _, rest = place.partition(",")
    areas = sf_area(rest.strip()) if rest else set()
    pair = corner(first)
    if not areas or not (pair or street(first)[1]):
        return place, None
    if pair:
        near = middle_of([n for n in sf_streets()["nodes"] if areas & set(n[3])])
        pin, name = find_corner(pair, near)
        if not pin:
            pin, name = guess_corner(pair, near)
        if not pin:
            return place, None
        halves = re.split(r"(\s+(?:and|at)\s+|\s*[&/@]\s*)", first.strip(), flags=re.I)
        real = name.split(" and ")
        halves[0], halves[2] = restyle(halves[0], real[0]), restyle(halves[2], real[1])
        return ", ".join(["".join(halves)] + ([rest.strip()] if rest else [])), pin
    pin, name = sf_street(first, areas)
    if not pin:
        return place, None
    full = name.removeprefix("the middle of ").removesuffix(" in that area")
    return ", ".join([restyle(first.strip(), full), rest.strip()]), pin


def guess_corner(pair, near):
    """A corner whose misspelled street name is close to a real one."""
    names = {street(full)[0] for full in sf_streets()["streets"]}
    options = [[half] if half[0] in names else
               [(n, half[1]) for n in difflib.get_close_matches(half[0], names, 3, .8)]
               for half in pair]
    for one in options[0]:
        for two in options[1]:
            pin, name = find_corner([one, two], near)
            if pin:
                return pin, name
    return None, ""


@functools.lru_cache(4096)
def away_from(area, spot):
    """Metres from a spot to the nearest street of a San Francisco area."""
    areas = sf_area(area)
    return areas if not areas else min(metres(spot, n) for n in sf_streets()["nodes"]
                         if areas & set(n[3]))


def odd_pin(place, pin, pins):
    """Why this pin looks wrong for its caption, or None."""
    area = place.partition(",")[2].strip()
    if not pin or not area:
        return None
    spot = (pin["lat"], pin["lng"])
    away, limit = away_from(area, spot), 900
    if away == set():
        near = [p for other, p in pins.items() if p and other != place
                and other.partition(",")[2].strip() == area]
        if not near or re.fullmatch(r"[A-Z]{2}|California|New York City", area):
            return None
        away, limit = min(metres(spot, (p["lat"], p["lng"])) for p in near), 8000
    if away < limit:
        return None
    return f"This pin is about {away / 1000:.1f} km from {area}."


def locate(place, pins):
    """{matches: [{pin, name, home}], near} for a caption, best first."""
    first = caption_parts(place)[0]
    area = place.partition(",")[2].strip()
    near = around(place, pins)
    areas = sf_area(area) if area else set()
    if areas:  # a San Francisco neighborhood
        near = middle_of([n for n in sf_streets()["nodes"] if areas & set(n[3])])
    pair = corner(first)
    if pair:
        if not near and area and "," not in area:
            # many cities have a Union Square: try the one in San Francisco
            near = area_spot(f"{area}, San Francisco", ("place", "boundary", "leisure"))
            near = near if in_sf(near) else None
        if not near and area:
            near = area_spot(area)
        if not near:  # no area given: assume San Francisco if photos are there
            placed = [p for p in pins.values() if p]
            placed = [p for p in placed if in_sf(p)] or placed
            near = placed and {k: sorted(p[k] for p in placed)[len(placed) // 2]
                               for k in ("lat", "lng")} or None
        # never fall back to a name search: it answers corners with a nearby shop
        pin, name = find_corner(pair, near) if near else (None, "")
    elif areas and street(first)[1]:
        pin, name = sf_street(first, areas)
    else:
        pin = None
    if pin:
        return {"matches": [{"pin": pin, "name": name, "home": False}], "near": near}
    if pair:
        return {"matches": [], "near": near}
    return {"matches": (near and named(first, near)) or named(place), "near": near}
