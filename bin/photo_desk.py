#!/usr/bin/env python3
"""Photo desk: add photos to the site from a page in your browser.

Open it with the Photo Desk app (made by bin/make_photo_desk_app.sh), or run
`python3 bin/photo_desk.py`. It serves only this Mac.

Photos you drop in are COPIED into .photo-desk/ (git-ignored) and prepared
there, so originals are never touched and an unfinished draft survives closing
the page. Preview builds the real site with the draft merged in. Nothing under
_data/ or assets/ changes until Publish, which writes the photos, commits just
those files to main, pushes, and waits for them to appear on the live site.
"""
import functools
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import unicodedata
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlencode, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ingest import (ORIENT_ROTATE, SOURCE_EXTS, exif_date, filename_date,
                    read_orientation, yaml_entry)
from web_sizes import (REPO, SIZES_PATH, WEB_ROOT, load_sizes, make_proof, make_web_sizes,
                       save_sizes)

DESK = os.path.join(REPO, ".photo-desk")
DRAFT_PATH = os.path.join(DESK, "draft.json")
ORIGINALS = os.path.join(DESK, "originals")
DRAFT_WEB = os.path.join(DESK, "web")          # <id>/<size>/photo.webp
PREVIEW_SRC = os.path.join(DESK, "preview_source")
PREVIEW_OUT = os.path.join(DESK, "preview_site")
DATA_DIR = os.path.join(REPO, "_data/photography")
PLACES_PATH = os.path.join(REPO, "_data/places.json")  # {place: {lat, lng}}, {} = off the map
LEAFLET = os.path.join(REPO, "assets/vendor/leaflet")
PAGE = os.path.join(REPO, "bin/photo_desk.html")

PORTS = range(4310, 4330, 2)   # desk on the first free one, preview on the next
MAX_UPLOAD = 200 * 1024 * 1024
IDLE_EXIT = 30 * 60
SIZES = ("600", "1600", "2560")
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css",
         ".js": "text/javascript", ".mjs": "text/javascript", ".xml": "application/xml",
         ".xsl": "application/xml", ".webp": "image/webp",
         ".jpeg": "image/jpeg", ".jpg": "image/jpeg", ".png": "image/png",
         ".svg": "image/svg+xml", ".txt": "text/plain; charset=utf-8"}


class DeskError(Exception):
    """A problem to show the user as is."""


# ---- reading the repo -------------------------------------------------------

def read_text(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def write_json(path, value):
    part = path + ".part"
    with open(part, "w", encoding="utf-8") as fh:
        json.dump(value, fh, indent=1, ensure_ascii=False, sort_keys=True)
        fh.write("\n")
    os.replace(part, path)


def load_places():
    return json.loads(read_text(PLACES_PATH)) if os.path.exists(PLACES_PATH) else {}


def projects():
    """Published projects as [{key, title}], in site order."""
    found = []
    folder = os.path.join(REPO, "_photography")
    for name in os.listdir(folder):
        if not name.endswith(".md") or name.startswith("."):
            continue
        front = read_text(os.path.join(folder, name)).split("---")[1]
        meta = dict(re.findall(r"^(\w+):[ \t]*(.*?)[ \t]*$", front, re.M))
        if meta.get("published") != "false" and meta.get("data_key"):
            found.append((int(meta.get("order") or 99), meta["data_key"],
                          meta.get("title", name).strip("\"'")))
    return [{"key": k, "title": t} for _, k, t in sorted(found)]


def used_places():
    """Every location on the site, most used first."""
    counts = {}
    for name in os.listdir(DATA_DIR):
        if name.endswith(".yml") and not name.startswith("."):
            text = read_text(os.path.join(DATA_DIR, name))
            for raw in re.findall(r"^[ \t]+location:[ \t]*(.+?)[ \t]*$", text, re.M):
                if raw.startswith('"'):
                    try:
                        raw = json.loads(raw)
                    except ValueError:
                        raw = raw.strip('"')
                if raw:
                    counts[raw] = counts.get(raw, 0) + 1
    return sorted(counts, key=lambda p: (-counts[p], p))


def caption_parts(place):
    return [part.strip() for part in place.split(",") if part.strip()]


def plain(name):
    """A name reduced to what matters when comparing: no case, dashes or quotes."""
    name = unicodedata.normalize("NFKD", name).casefold()
    return " ".join(re.sub(r"[^\w\s,&/]|_", " ", re.sub(r"['\u2019]|[\u0300-\u036f]", "", name)).split())


def read_folders(folders):
    """(project, location) from folder names, outermost first; "" when unclear.

    A folder counts as a place if it's one already on the site, or is written
    like a caption ("Name, Area"). Names like "Export" or "Day 2" are ignored.
    """
    by_project = {plain(n): p["key"] for p in projects() for n in (p["key"], p["title"])}
    places = used_places()
    by_place, by_first = {}, {}
    for place in places:
        by_place.setdefault(plain(place), place)
        by_first.setdefault(plain(caption_parts(place)[0]), set()).add(plain(place))
    project = location = ""
    for name in reversed(folders):
        name = unicodedata.normalize("NFC", name.replace(":", "/"))  # Finder's "/"
        name = re.sub(r"^\d{4}([-_. ]?\d{2}){0,2}[-_. ]+(?=\D)", "", name)
        name, key = " ".join(name.split()), plain(name)
        if key in by_project:
            project = project or by_project[key]
        elif not location:
            same = by_first.get(key, set())
            if key in by_place:
                location = by_place[key]
            elif len(same) == 1:
                location = by_place[next(iter(same))]
            elif len(caption_parts(name)) > 1 and not any(
                    part.isdigit() for part in caption_parts(name)):  # a date
                location = name
    return project, location


picker_lock = threading.Lock()
# A Mac folder window, kept above the browser. Prints one path per line.
PICKER = """
ObjC.import("AppKit");
const app = $.NSApplication.sharedApplication;
app.setActivationPolicy($.NSApplicationActivationPolicyAccessory);
const panel = $.NSOpenPanel.openPanel;
panel.canChooseDirectories = true;
panel.canChooseFiles = false;
panel.allowsMultipleSelection = true;
panel.message = "Choose folders of photos. Shift-click or \u2318-click to pick several.";
panel.prompt = "Add";
panel.level = $.NSModalPanelWindowLevel;
app.activateIgnoringOtherApps(true);
const paths = [];
if (panel.runModal == $.NSModalResponseOK)
  for (let i = 0; i < panel.URLs.count; i++) paths.push(panel.URLs.objectAtIndex(i).path.js);
paths.join("\\n");
"""


def choose_folders():
    """Folders picked in a Mac window ([] when cancelled). Browsers allow only one."""
    if not picker_lock.acquire(blocking=False):
        raise DeskError("The folder window is already open.")
    try:
        done = subprocess.run(["osascript", "-l", "JavaScript", "-e", PICKER],
                              capture_output=True, text=True)
    finally:
        picker_lock.release()
    if done.returncode:
        raise DeskError("Couldn't open the folder window. You can drag folders "
                        "from Finder onto this page instead.")
    return [line for line in done.stdout.splitlines() if line]


def photos_in(folders):
    """[{path, name, folders}] for every photo inside, each file once."""
    found = {}
    for top in folders:
        top = os.path.realpath(top)
        for where, inner, names in os.walk(top):
            inner[:] = sorted(d for d in inner if not d.startswith("."))
            trail = os.path.relpath(where, os.path.dirname(top)).split(os.sep)
            for name in names:
                if not name.startswith(".") and \
                        os.path.splitext(name)[1].lower() in SOURCE_EXTS:
                    path = os.path.join(where, name)
                    found.setdefault(path, {"path": path, "name": name, "folders": trail})
    return list(found.values())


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


SF_STREETS = os.path.join(REPO, "bin", "sf_streets.json")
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
    name = " ".join(text.split(",")[0].lower().replace("-", " ").split())
    name = AREA_NAMES.get(name, name)
    name = re.sub(r"^the | (district|neighborhood)$", "", name)
    if not name:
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


def lookup(query, near=None, kinds=None):
    """(pin, name) of the best OpenStreetMap match, or (None, "").

    A street comes back in many pieces; this uses the piece nearest
    `near`, or nearest their middle.
    """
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
                found = json.load(response)
        except (OSError, ValueError):
            raise DeskError("Couldn't reach OpenStreetMap to look this up. "
                            "You can still click the map to place the pin.")
        finally:
            time.sleep(1)
    if kinds:
        found = [f for f in found if f.get("category") in kinds]
    if not found:
        return None, ""
    best = found[0]
    if best.get("category") == "highway" and street(query.split(",")[0])[1]:
        pieces = [f for f in found if f.get("category") == "highway"
                  and f.get("name") == best.get("name")]
        spots = [(float(f["lat"]), float(f["lon"])) for f in pieces]
        middle = ((near["lat"], near["lng"]) if near else
                  tuple(sorted(axis)[len(axis) // 2] for axis in zip(*spots)))
        best = min(zip(spots, pieces), key=lambda x: metres(x[0], middle))[1]
    return (clean_pin({"lat": best["lat"], "lng": best["lon"]}),
            ", ".join(best["display_name"].split(", ")[:3]))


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


def safe_name(name):
    """A filename that is safe in a URL path and as a plain YAML value."""
    stem, ext = os.path.splitext(os.path.basename(name.replace("\\", "/")))
    stem = re.sub(r"[^\w .~()+-]", "-", stem).strip(" .-~+") or "photo"
    return stem + (ext if ext.lower() in (".jpg", ".jpeg") else ".jpg")


def run(cmd, timeout=60, stdin=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="en_US.UTF-8")
    try:
        r = subprocess.run(cmd, cwd=REPO, input=stdin, capture_output=True,
                           text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise DeskError(f"{cmd[0]} {cmd[1]} took too long. Check your "
                        "internet connection and try again.")
    if r.returncode != 0:
        detail = (r.stderr.strip() or r.stdout.strip())[-600:]
        raise DeskError(f"{cmd[0]} {cmd[1]} failed: {detail}")
    return r.stdout


def git(*args, **kw):
    return run(["git", *args], **kw)


# ---- the draft --------------------------------------------------------------

SITE_LIMIT = 10 ** 9  # GitHub Pages: a published site may be at most 1 GB


def site_storage():
    """(bytes in the committed site, average bytes one photo adds to it)."""
    total = web = 0
    names = set()
    for line in git("ls-tree", "-r", "-l", "-z", "HEAD").split("\0"):
        if not line:
            continue
        info, path = line.split("\t", 1)
        size = info.split()[3]
        if size == "-" or path.startswith("bin/"):  # bin/ isn't published
            continue
        total += int(size)
        if path.startswith("assets/photography_web/"):
            web += int(size)
            project, _, name = path.split("/", 2)[2].split("/", 2)
            names.add((project, name))
    return total, web // len(names) if names else 700_000


def folder_bytes(folder):
    return sum(os.path.getsize(os.path.join(base, name))
               for base, _, names in os.walk(folder) for name in names
               if name.endswith(".webp"))


class Desk:
    def __init__(self):
        os.makedirs(ORIGINALS, exist_ok=True)
        self.lock = threading.RLock()
        self.workers = ThreadPoolExecutor(4)    # quick proofs
        self.finishers = ThreadPoolExecutor(2)  # publish-quality versions
        self.finishing = {}  # id -> its running finisher
        self.last_seen = time.time()
        self.publishing = {"phase": "idle"}
        self.preview_lock = threading.Lock()
        self.preview_names = {}
        self.storage = site_storage()
        self.skipped = 0  # copies of photos already here, found while preparing
        self.draft = {"photos": [], "places": {}, "committed": None,
                      "last_project": None}
        if os.path.exists(DRAFT_PATH):
            self.draft.update(json.loads(read_text(DRAFT_PATH)))
        self.clean(p for _, p in self.draft.pop("removed", []))
        for photo in self.draft["photos"]:
            photo.setdefault("picked", False)
            photo.setdefault("full", "w" in photo)
            if photo["full"] and "bytes" not in photo:
                photo["bytes"] = folder_bytes(os.path.join(DRAFT_WEB, photo["id"]))
            if photo["status"] == "working":
                self.workers.submit(self.prepare, photo["id"])

    def save(self):
        # compact: this runs after every photo, and indenting 1,000 of them is slow
        with open(DRAFT_PATH + ".part", "w", encoding="utf-8") as fh:
            fh.write(json.dumps(self.draft, ensure_ascii=False))
        os.replace(DRAFT_PATH + ".part", DRAFT_PATH)

    def find(self, pid):
        return next((p for p in self.draft["photos"] if p["id"] == pid), None)

    def original(self, photo):
        return os.path.join(ORIGINALS, photo["id"] + photo["ext"])

    def pins(self):
        """Saved pins with the draft's on top."""
        return {place: pin for place, pin in
                {**load_places(), **self.draft["places"]}.items()
                if isinstance(pin, dict)}

    def find_pin(self, place):
        """Look a caption up; {pin} when found, else {near} to start from."""
        place = " ".join(str(place).split())
        if not place:
            raise DeskError("Type a location first.")
        with self.lock:
            near = around(place, self.pins())
            pins = [p for p in self.pins().values() if p]
        first = caption_parts(place)[0]
        area = place.partition(",")[2].strip()
        areas = sf_area(area) if area else set()
        if areas:  # a San Francisco neighborhood
            near = middle_of([n for n in sf_streets()["nodes"] if areas & set(n[3])])
        pair = corner(first)
        if pair:
            if not near and area and "," not in area:
                # many cities have a Union Square: try the one in San Francisco
                near = lookup(f"{area}, San Francisco",
                              kinds=("place", "boundary", "leisure"))[0]
                near = near if in_sf(near) else None
            if not near and area:
                near = lookup(area)[0]
            if not near:  # no area given: assume San Francisco if photos are there
                pins = [p for p in pins if in_sf(p)] or pins
            if not near and pins:
                near = {k: sorted(p[k] for p in pins)[len(pins) // 2]
                        for k in ("lat", "lng")}
            # never fall back to a name search: it answers corners with a nearby shop
            pin, name = find_corner(pair, near) if near else (None, "")
            return {"pin": pin, "name": name, "near": near}
        if areas and street(first)[1]:
            pin, name = sf_street(first, areas)
            if pin:
                return {"pin": pin, "name": name, "near": near}
        pin, name = lookup(first, near) if near else (None, "")
        if not pin:
            pin, name = lookup(place)
        return {"pin": pin, "name": name, "near": near}

    def add(self, name, project, tmp, digest, folders=()):
        ext = os.path.splitext(name)[1].lower()
        folder_project, location = read_folders(folders)
        with self.lock:
            same = next((p for p in self.draft["photos"]
                         if p["digest"] == digest), None)
            if same:
                os.remove(tmp)
                return {"id": same["id"], "already": True}
            photo = {"id": secrets.token_hex(8), "filename": safe_name(name),
                     "ext": ext, "digest": digest,
                     "project": folder_project or project,
                     "location": location, "date": "", "featured": False,
                     "status": "working", "picked": False, "full": False}
            os.replace(tmp, self.original(photo))
            photo["date"] = (exif_date(self.original(photo))
                             or filename_date(name) or "")
            self.draft["photos"].append(photo)
            self.draft["last_project"] = project
            self.save()
        self.workers.submit(self.prepare, photo["id"])
        return {"id": photo["id"], "fromFolder": bool(folder_project or location)}

    def add_folders(self, project):
        """Let the user pick folders and list their photos at once.

        Copying and proofs happen in the background, in order.
        """
        if project not in [p["key"] for p in projects()]:
            raise DeskError("Choose a project first.")
        folders = choose_folders()
        if not folders:
            return {"cancelled": True}
        read, new, filled, already = {}, [], 0, 0
        with self.lock:
            here = {p.get("source") for p in self.draft["photos"]}
        for found in sorted(photos_in(folders), key=lambda p: (
                p["folders"], [int(n) if n.isdigit() else n.lower()
                               for n in re.split(r"(\d+)", p["name"])])):
            if found["path"] in here:
                already += 1
                continue
            trail = tuple(found["folders"])
            if trail not in read:
                read[trail] = read_folders(trail)
            folder_project, location = read[trail]
            filled += bool(folder_project or location)
            new.append({"id": secrets.token_hex(8), "filename": safe_name(found["name"]),
                        "ext": os.path.splitext(found["name"])[1].lower(),
                        "source": found["path"], "digest": None,
                        "project": folder_project or project, "location": location,
                        "date": "", "featured": False, "status": "working",
                        "picked": False, "full": False})
        with self.lock:
            self.draft["photos"] += new
            self.draft["last_project"] = project
            self.save()
        for photo in new:
            self.workers.submit(self.prepare, photo["id"])
        return {"ids": [p["id"] for p in new], "filled": filled, "already": already}

    def bring_in(self, photo):
        """Copy a listed photo into the desk; False if the desk already has it."""
        own = self.original(photo)
        if not 0 < os.path.getsize(photo["source"]) <= MAX_UPLOAD:
            raise DeskError("empty or larger than 200 MB")
        # -c clones on the same drive: instant, and takes no extra space
        if subprocess.run(["/bin/cp", "-c", photo["source"], own],
                          capture_output=True).returncode:
            shutil.copyfile(photo["source"], own)
        with open(own, "rb") as fh:
            digest = hashlib.file_digest(fh, "sha256").hexdigest()
        date = exif_date(own) or filename_date(os.path.basename(photo["source"])) or ""
        with self.lock:
            kept = self.find(photo["id"])
            if not kept:
                return False
            if any(p["digest"] == digest for p in self.draft["photos"] if p is not kept):
                self.draft["photos"].remove(kept)
                self.skipped += 1
                self.save()
                return False
            kept.update(digest=digest, date=kept["date"] or date)
        return True

    def prepare(self, pid):
        with self.lock:
            photo = self.find(pid)
            if not photo:
                return
            src, listed = self.original(photo), dict(photo)
        try:
            if not listed["digest"] and not self.bring_in(listed):
                self.clean([listed])
                return
            turn = ORIENT_ROTATE.get(read_orientation(src), 0)
            make_proof(src, pid, "photo", turn, root=DRAFT_WEB)
            result = {"status": "ready"}
        except Exception:
            traceback.print_exc()
            result = {"status": "failed"}
        with self.lock:
            photo = self.find(pid)
            if photo:
                photo.update(result)
                self.save()
                if photo["picked"] and photo["status"] == "ready":
                    self.start_finishing(pid)
            elif pid not in [p["id"] for _, p in self.draft.get("removed", [])]:
                self.clean([listed])  # removed for good while it was being prepared

    def finish(self, pid):
        """Make a photo's publish-quality versions, replacing its proofs."""
        with self.lock:
            photo = self.find(pid)
            if not photo or photo["full"]:
                return
            src = self.original(photo)
        turn = ORIENT_ROTATE.get(read_orientation(src), 0)
        size = make_web_sizes(src, pid, "photo", turn, root=DRAFT_WEB)
        with self.lock:
            photo = self.find(pid)
            if photo:
                photo.update(size, full=True, bytes=folder_bytes(
                    os.path.join(DRAFT_WEB, pid)))
                self.save()
            elif pid not in [p["id"] for _, p in self.draft.get("removed", [])]:
                shutil.rmtree(os.path.join(DRAFT_WEB, pid), ignore_errors=True)

    def start_finishing(self, pid):
        with self.lock:
            running = self.finishing.get(pid)
            if not running or running.done():
                running = self.finishing[pid] = self.finishers.submit(self.finish, pid)
            return running

    def finish_all(self, photos):
        """Wait until these photos are all ready to publish."""
        todo = [(p, self.start_finishing(p["id"])) for p in photos if not p["full"]]
        for photo, running in todo:
            try:
                running.result()
            except Exception:
                traceback.print_exc()
                raise DeskError(f"Couldn't prepare {photo['filename']}. "
                                "Remove it from the desk and add it again.")

    def going(self):
        """The photos that will be published: the picks, or all if none is picked."""
        return [p for p in self.draft["photos"] if p["picked"]] or self.draft["photos"]

    def duplicates(self, sizes):
        """ids to publish whose filename is taken, on the site or by another."""
        seen, dup = set(), set()
        for p in self.going():
            key = (p["project"], p["filename"].lower())
            taken = {n.lower() for n in sizes.get(p["project"], {})}
            if key in seen or key[1] in taken:
                dup.add(p["id"])
            seen.add(key)
        return dup

    def state(self):
        sizes = load_sizes()
        with self.lock:
            dup, pins = self.duplicates(sizes), self.pins()
            photos = [{**{k: p.get(k) for k in (
                "id", "filename", "project", "location", "date", "featured",
                "status", "picked")},
                "pin": pins.get(p["location"]),  # None until it is placed
                "duplicate": p["id"] in dup} for p in self.draft["photos"]]
            used, each = self.storage
            storage = {"used": used, "each": each, "limit": SITE_LIMIT,
                       "adding": sum(p.get("bytes") or each for p in self.going())}
            waiting = bool(self.draft["committed"])
            publishing = dict(self.publishing)
            last = self.draft["last_project"]
        listed = projects()
        recent = list(dict.fromkeys(
            p["location"] for p in reversed(photos) if p["location"]))
        places = recent + [p for p in used_places() if p not in recent]
        return {"photos": photos, "projects": listed, "places": places,
                "publishing": publishing,
                "waiting": waiting, "skipped": self.skipped,
                "storage": storage,
                "lastProject": last if last in [p["key"] for p in listed]
                else listed[0]["key"]}

    def check_editable(self):
        if self.publishing["phase"] == "working":
            raise DeskError("Publishing is in progress. Try again in a moment.")

    def edit(self, ids, changes):
        with self.lock:
            self.check_editable()
            photos = [p for p in map(self.find, ids) if p]
            if "project" in changes and changes["project"] not in [
                    p["key"] for p in projects()]:
                raise DeskError("That project doesn't exist.")
            if changes.get("date"):
                try:
                    time.strptime(changes["date"], "%Y-%m-%d")
                except ValueError:
                    raise DeskError("That date isn't valid.")
            if "location" in changes:
                changes["location"] = " ".join(str(changes["location"]).split())
            if "pin" in changes:
                changes["pin"] = clean_pin(changes["pin"])
            for p in photos:
                for key in ("project", "location", "date"):
                    if key in changes:
                        p[key] = str(changes[key])
                if "featured" in changes:
                    p["featured"] = bool(changes["featured"])
                if "picked" in changes:
                    p["picked"] = bool(changes["picked"])
                    if p["picked"] and p["status"] == "ready" and not p["full"]:
                        self.start_finishing(p["id"])
                if "pin" in changes and p["location"]:
                    self.draft["places"][p["location"]] = changes["pin"]
                if changes.get("keepBoth"):
                    self.rename(p)
            if "project" in changes:
                self.draft["last_project"] = changes["project"]
            self.save()

    def rename(self, photo):
        taken = {n.lower() for n in load_sizes().get(photo["project"], {})}
        taken |= {p["filename"].lower() for p in self.draft["photos"]
                  if p is not photo and p["project"] == photo["project"]}
        stem, ext = os.path.splitext(photo["filename"])
        n = 2
        while f"{stem}-{n}{ext}".lower() in taken:
            n += 1
        photo["filename"] = f"{stem}-{n}{ext}"

    def remove(self, ids):
        with self.lock:
            self.check_editable()
            gone = [(i, p) for i, p in enumerate(self.draft["photos"])
                    if p["id"] in ids]
            if not gone:
                return
            self.draft["photos"] = [p for p in self.draft["photos"]
                                    if p["id"] not in ids]
            older = self.draft.get("removed", [])
            self.draft["removed"] = gone  # kept until the next removal, for undo
            self.save()
        self.clean(p for _, p in older)

    def restore(self):
        """Put the last removed photos back where they were; return their ids."""
        with self.lock:
            self.check_editable()
            back = self.draft.pop("removed", [])
            here = {p["digest"] for p in self.draft["photos"] if p["digest"]}
            again = [p for _, p in back if p["digest"] in here]  # added anew since
            back = [(i, p) for i, p in back if p["digest"] not in here]
            for i, photo in back:
                self.draft["photos"].insert(i, photo)
            self.save()
        self.clean(again)
        for _, photo in back:
            if photo["status"] == "working":
                self.workers.submit(self.prepare, photo["id"])
        return [p["id"] for _, p in back]

    def clean(self, photos):
        """Delete the desk's own copies."""
        for p in photos:
            if os.path.exists(self.original(p)):
                os.remove(self.original(p))
            shutil.rmtree(os.path.join(DRAFT_WEB, p["id"]), ignore_errors=True)

    # ---- preview ------------------------------------------------------------

    def preview(self):
        """Build the site with the draft merged in; return the page to open."""
        with self.preview_lock:
            with self.lock:
                ready = [dict(p) for p in self.going() if p["status"] == "ready"]
            if not ready:
                raise DeskError("There's nothing ready to preview yet.")
            self.finish_all(ready)
            with self.lock:
                photos = [dict(p) for p in map(self.find, [p["id"] for p in ready]) if p]
                pins = self.pins()
            shutil.rmtree(PREVIEW_SRC, ignore_errors=True)
            os.makedirs(os.path.join(PREVIEW_SRC, "assets"))
            skip = shutil.ignore_patterns(".*")
            for name in os.listdir(REPO):
                path = os.path.join(REPO, name)
                if name.startswith(".") or name in ("_site",):
                    continue
                if os.path.isdir(path) and name.startswith("_"):
                    shutil.copytree(path, os.path.join(PREVIEW_SRC, name),
                                    ignore=skip)
                elif os.path.isfile(path) and not name.startswith("Gemfile"):
                    shutil.copy(path, PREVIEW_SRC)
            for name in ("images", "journal", "vendor"):
                path = os.path.join(REPO, "assets", name)
                if os.path.isdir(path):
                    shutil.copytree(path, os.path.join(
                        PREVIEW_SRC, "assets", name), ignore=skip)

            data = os.path.join(PREVIEW_SRC, "_data")
            sizes, names = load_sizes(), {}
            for p in photos:
                name = p["filename"]
                if name in sizes.get(p["project"], {}):
                    name = p["id"] + ".jpg"  # unresolved duplicate
                sizes.setdefault(p["project"], {})[name] = {"w": p["w"], "h": p["h"]}
                names[(p["project"], name)] = p["id"]
                # the leading newlines keep this independent of how the file ends
                entry = (f"\n\n- filename: {name}\n  location: "
                         f"{json.dumps(p['location'], ensure_ascii=False)}\n")
                entry += f"  date: {p['date']}\n" if p["date"] else ""
                entry += "  featured: true\n" if p["featured"] else ""
                with open(os.path.join(data, "photography", p["project"] + ".yml"),
                          "a", encoding="utf-8") as fh:
                    fh.write(entry)
            write_json(os.path.join(data, "photo_sizes.json"), sizes)
            write_json(os.path.join(data, "places.json"), pins)
            run(["bundle", "exec", "jekyll", "build", "-q", "--source",
                 PREVIEW_SRC, "--destination", PREVIEW_OUT], timeout=120)
            self.preview_names = names
            return f"/photography/{photos[-1]['project']}/"

    def preview_file(self, path):
        """Local file behind a preview URL path, or None."""
        m = re.fullmatch(r"/assets/photography_web/([^/]+)/(\d+)/([^/]+)\.webp", path)
        if m and m[2] in SIZES:
            pid = self.preview_names.get((m[1], m[3]))
            draft = pid and os.path.join(DRAFT_WEB, pid, m[2], "photo.webp")
            if draft and os.path.exists(draft):  # gone once it's published
                return draft
            return inside(WEB_ROOT, f"{m[1]}/{m[2]}/{m[3]}.webp")
        found = inside(PREVIEW_OUT, path.lstrip("/"))
        if found and os.path.isdir(found):
            found = os.path.join(found, "index.html")
        return found

    # ---- publish ------------------------------------------------------------

    def preflight(self):
        """Check that publishing can go ahead; return things to confirm."""
        with self.lock:
            photos = self.going()
            committed = self.draft["committed"]
            if not committed:
                if not photos:
                    raise DeskError("Add some photos first.")
                dup = self.duplicates(load_sizes())
                if any(p["status"] != "ready" or not p["location"]
                       or not p["date"] or p["id"] in dup for p in photos):
                    raise DeskError("Some photos still need attention.")
        branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
        if branch != "main":
            raise DeskError(f"The site folder is on the “{branch}” branch. "
                            "Switch it to main to publish.")
        try:
            git("fetch", "-q", "origin", "main")
        except DeskError as e:
            raise DeskError(f"Couldn't reach GitHub. {e}")
        ahead, behind = map(int, git("rev-list", "--left-right", "--count",
                                     "HEAD...origin/main").split())
        if behind and ahead:
            raise DeskError("This folder and GitHub have different changes. "
                            "They need to be merged before you can publish.")
        if behind:
            git("merge", "-q", "--ff-only", "origin/main")
        notes = []
        others = ahead - (1 if committed else 0)
        if others > 0:
            notes.append(f"{others} earlier change{'s' if others > 1 else ''} "
                         "on this Mac that you haven't published will go live too.")
        if not committed:
            files = {os.path.join(DATA_DIR, p["project"] + ".yml") for p in photos}
            changed = git("status", "--porcelain", "--", SIZES_PATH,
                          PLACES_PATH, *sorted(files)).splitlines()
            if changed:
                notes.append("Unsaved edits in these files will be included: "
                             + ", ".join(c[3:] for c in changed) + ".")
        return notes

    def start_publish(self, accepted):
        with self.lock:
            self.check_editable()
            self.publishing = {"phase": "working", "step": "check"}
        try:
            notes = self.preflight()
            if [n for n in notes if n not in accepted]:
                self.publishing = {"phase": "idle"}
                return {"confirm": notes}
        except Exception:
            self.publishing = {"phase": "idle"}
            raise
        with self.lock:
            ids = [p["id"] for p in self.going()]
        threading.Thread(target=self.publish, args=(ids,), daemon=True).start()
        return {"started": True}

    def publish(self, ids):
        try:
            if not self.draft["committed"]:
                self.publishing = {"phase": "working", "step": "save"}
                self.finish_all([p for p in map(self.find, ids) if p])
                self.commit(ids)
                self.storage = site_storage()
            self.publishing = {"phase": "working", "step": "upload"}
            git("push", "-q", "origin", "main", timeout=1800)
            with self.lock:
                done = self.draft["committed"]
                self.draft["committed"] = None
                self.save()
            self.clean(done["photos"])
            info = {"count": len(done["photos"]), "url": done["url"]}
            self.publishing = {"phase": "working", "step": "live", **info}
            live = self.wait_until_live(done["check"])
            self.publishing = {"phase": "done", "live": live, **info}
        except DeskError as e:
            self.publishing = {"phase": "error", "message": str(e)}
        except Exception as e:
            traceback.print_exc()
            self.publishing = {"phase": "error", "message": f"Something went wrong: {e}"}

    def commit(self, ids):
        """Write the draft into the site and commit exactly those files."""
        with self.lock:
            photos = [dict(p) for p in self.draft["photos"] if p["id"] in ids]
            keys = list(dict.fromkeys(p["project"] for p in photos))
            data = [SIZES_PATH, PLACES_PATH] + [
                os.path.join(DATA_DIR, k + ".yml") for k in keys]
            before = {}
            for path in data:
                before[path] = None
                if os.path.exists(path):
                    with open(path, "rb") as fh:
                        before[path] = fh.read()
            copied = []
            try:
                sizes, places, pins = load_sizes(), load_places(), self.pins()
                for p in photos:
                    for size in SIZES:
                        src = os.path.join(DRAFT_WEB, p["id"], size, "photo.webp")
                        if os.path.exists(src):
                            dest = os.path.join(WEB_ROOT, p["project"], size,
                                                p["filename"] + ".webp")
                            os.makedirs(os.path.dirname(dest), exist_ok=True)
                            copied.append(dest)
                            shutil.copyfile(src, dest)
                    sizes.setdefault(p["project"], {})[p["filename"]] = {
                        "w": p["w"], "h": p["h"]}
                    if p["location"] in pins:
                        places[p["location"]] = pins[p["location"]]
                    if not yaml_entry(p["project"], p["filename"], p["date"],
                                      p["location"], p["featured"]):
                        raise DeskError(f"{p['filename']} is already listed.")
                save_sizes(sizes)
                write_json(PLACES_PATH, places)
                git("add", "--", *data, *copied)
                git("commit", "-q", "-F", "-", "--only", "--", *data, *copied,
                    stdin=commit_message(photos, keys))
            except Exception:
                for path, content in before.items():
                    if content is not None:
                        with open(path, "wb") as fh:
                            fh.write(content)
                    elif os.path.exists(path):
                        os.remove(path)
                for path in copied:
                    if os.path.exists(path):
                        os.remove(path)
                subprocess.run(["git", "reset", "-q", "--", *data, *copied],
                               cwd=REPO, capture_output=True)
                raise
            base = re.search(r'^url:\s*"?([^"\s]+)',
                             read_text(os.path.join(REPO, "_config.yml")), re.M)[1]
            first = photos[0]
            self.draft["committed"] = {
                "photos": photos, "url": f"{base}/photography/{keys[0]}/",
                "check": f"{base}/assets/photography_web/{first['project']}/600/"
                         f"{quote(first['filename'])}.webp"}
            self.draft["photos"] = [p for p in self.draft["photos"] if p["id"] not in ids]
            kept = {p["location"] for p in self.draft["photos"]}
            self.draft["places"] = {place: pin for place, pin in
                                    self.draft["places"].items() if place in kept}
            self.save()

    @staticmethod
    def wait_until_live(url, tries=45, pause=8):
        for _ in range(tries):
            try:
                req = urllib.request.Request(url, method="HEAD")
                if urllib.request.urlopen(req, timeout=10).status == 200:
                    return True
            except OSError:
                pass
            time.sleep(pause)
        return False


def commit_message(photos, keys):
    if len(photos) == 1:
        return f"Add {os.path.splitext(photos[0]['filename'])[0]} to {keys[0]}\n"
    counts = [f"{sum(p['project'] == k for p in photos)} to {k}" for k in keys]
    return f"Add {len(photos)} photos: {', '.join(counts)}\n"


def inside(root, relative):
    """Path under root, or None if it doesn't exist or escapes root."""
    path = os.path.realpath(os.path.join(root, relative))
    if path != os.path.realpath(root) and \
            not path.startswith(os.path.realpath(root) + os.sep):
        return None
    return path if os.path.exists(path) else None


# ---- web server -------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def allowed_host(self):
        # refuse requests that reached us through another site's domain name
        port = self.server.server_port
        if self.headers.get("Host") in (f"localhost:{port}", f"127.0.0.1:{port}"):
            return True
        self.reply(403, b"", "text/plain")
        return False

    def reply(self, status, body, kind):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def reply_file(self, path):
        if not path or not os.path.isfile(path):
            return self.reply(404, b"Not found", "text/plain")
        with open(path, "rb") as fh:
            body = fh.read()
        kind = TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")
        self.reply(200, body, kind)


class PreviewHandler(Handler):
    def do_GET(self):
        if self.allowed_host():
            path = unquote(urlsplit(self.path).path)
            self.reply_file(self.server.desk.preview_file(path))

    do_HEAD = do_GET


class DeskHandler(Handler):
    def json(self, value, status=200):
        self.reply(status, json.dumps(value).encode(), "application/json")

    def do_GET(self):
        if not self.allowed_host():
            return
        desk, path = self.server.desk, urlsplit(self.path).path
        if path == "/":
            page = read_text(PAGE).replace("{{TOKEN}}", self.server.token)
            return self.reply(200, page.encode(), TYPES[".html"])
        if path == "/api/hello":
            return self.json({"app": "photo-desk", "repo": REPO})
        m = re.fullmatch(r"/photo/([0-9a-f]{16})/(600|1600)", path)
        if m:
            return self.reply_file(os.path.join(DRAFT_WEB, m[1], m[2], "photo.webp"))
        if path in ("/leaflet/leaflet.js", "/leaflet/leaflet.css"):
            return self.reply_file(os.path.join(LEAFLET, os.path.basename(path)))
        if path == "/api/state" and self.authorized():
            desk.last_seen = time.time()
            return self.json(desk.state())
        if path != "/api/state":
            self.reply(404, b"Not found", "text/plain")

    def authorized(self):
        # only the desk's own page knows the token, so other sites can't act here
        if secrets.compare_digest(self.headers.get("X-Desk-Token", ""),
                                  self.server.token):
            return True
        self.close_connection = True
        self.json({"error": "Reload the page to keep going."}, 403)
        return False

    def do_POST(self):
        if not self.allowed_host() or not self.authorized():
            return
        desk = self.server.desk
        desk.last_seen = time.time()
        url = urlsplit(self.path)
        try:
            if url.path == "/api/upload":
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                return self.json(self.upload(query))
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            if url.path == "/api/edit":
                desk.edit(body["ids"], body["changes"])
                self.json({"ok": True})
            elif url.path == "/api/add-folders":
                self.json(desk.add_folders(body["project"]))
            elif url.path == "/api/find":
                self.json(desk.find_pin(body["place"]))
            elif url.path == "/api/remove":
                desk.remove(body["ids"])
                self.json({"ok": True})
            elif url.path == "/api/restore":
                self.json({"ids": desk.restore()})
            elif url.path == "/api/dismiss":
                if desk.publishing["phase"] in ("done", "error"):
                    desk.publishing = {"phase": "idle"}
                self.json({"ok": True})
            elif url.path == "/api/preview":
                port = self.server.preview_port
                self.json({"url": f"http://localhost:{port}{desk.preview()}"})
            elif url.path == "/api/publish":
                self.json(desk.start_publish(body.get("accepted", [])))
            else:
                self.json({"error": "Not found"}, 404)
        except DeskError as e:
            self.json({"error": str(e)}, 400)
        except Exception as e:
            traceback.print_exc()
            self.json({"error": f"Something went wrong: {e}"}, 500)

    def upload(self, query):
        self.close_connection = True  # the body may be left unread on refusal
        name = query.get("name", "")
        length = int(self.headers.get("Content-Length") or 0)
        if os.path.splitext(name)[1].lower() not in SOURCE_EXTS:
            raise DeskError(f"{name} isn't a JPEG, PNG or HEIC photo.")
        if not 0 < length <= MAX_UPLOAD:
            raise DeskError(f"{name} is empty or larger than 200 MB.")
        if query.get("project") not in [p["key"] for p in projects()]:
            raise DeskError("Choose a project first.")
        try:
            folders = [str(f) for f in json.loads(query.get("folders", "[]"))]
        except (ValueError, TypeError):
            folders = []
        tmp = os.path.join(ORIGINALS, "." + secrets.token_hex(8))
        digest, left = hashlib.sha256(), length
        with open(tmp, "wb") as fh:
            while left:
                chunk = self.rfile.read(min(left, 1 << 20))
                if not chunk:
                    break
                digest.update(chunk)
                fh.write(chunk)
                left -= len(chunk)
        if left:
            os.remove(tmp)
            raise DeskError(f"{name} didn't copy completely. Try it again.")
        return self.server.desk.add(name, query["project"], tmp,
                                    digest.hexdigest(), folders)


def already_running(port):
    try:
        with urllib.request.urlopen(f"http://localhost:{port}/api/hello",
                                    timeout=2) as r:
            return json.load(r) == {"app": "photo-desk", "repo": REPO}
    except (OSError, ValueError):
        return False


def main():
    show = "--no-open" not in sys.argv
    for port in PORTS:
        if already_running(port):
            print(f"Photo desk is already open at http://localhost:{port}/")
            if show:
                subprocess.run(["open", f"http://localhost:{port}/"])
            return
    for port in PORTS:
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), DeskHandler)
        except OSError:
            continue
        try:
            preview = ThreadingHTTPServer(("127.0.0.1", port + 1), PreviewHandler)
            break
        except OSError:
            server.server_close()
    else:
        sys.exit("No free port for the photo desk.")
    desk = Desk()
    server.desk = preview.desk = desk
    server.token = secrets.token_urlsafe(24)
    server.preview_port = port + 1
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=preview.serve_forever, daemon=True).start()
    print(f"Photo desk: http://localhost:{port}/", flush=True)
    if show:
        subprocess.run(["open", f"http://localhost:{port}/"])
    try:
        # quit by itself once the page has been closed for a while
        while (time.time() - desk.last_seen < IDLE_EXIT
               or desk.publishing["phase"] == "working"):
            time.sleep(5)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
