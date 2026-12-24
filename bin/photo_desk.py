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
from urllib.parse import parse_qs, quote, unquote, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ingest import (ORIENT_ROTATE, SOURCE_EXTS, exif_date, filename_date,
                    read_orientation, yaml_entry)
from places import (DeskError, caption_parts, clean_pin, locate, odd_pin, plain,
                    same_place, spelling, street_slip)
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


def caption_of(line):
    """The caption on a line of a project's YAML, or ""."""
    match = re.match(r"\s+location:[ \t]*(.+?)[ \t]*$", line)
    if not match:
        return ""
    raw = match[1]
    if raw.startswith('"'):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = raw.strip('"')
    return raw.strip()


def read_site():
    """Every published photo, as {id: {project, filename, location, ...}}."""
    covers = {}
    folder = os.path.join(REPO, "_photography")
    for name in os.listdir(folder):
        if name.endswith(".md") and not name.startswith("."):
            meta = dict(re.findall(r"^(\w+):[ \t]*(.*?)[ \t]*$",
                                   read_text(os.path.join(folder, name)).split("---")[1], re.M))
            covers[meta.get("data_key")] = meta.get("cover", "").strip("\"'")
    found = {}
    for project in projects():
        key = project["key"]
        for entry in split_entries(read_text(os.path.join(DATA_DIR, key + ".yml")))[1]:
            name, date = field(entry, "filename"), field(entry, "date")
            pid = hashlib.sha256(f"{key}/{name}".encode()).hexdigest()[:16]
            found[pid] = {"id": pid, "filename": name, "project": key,
                          "location": next(filter(None, map(caption_of, entry.splitlines())), ""),
                          "date": date[:10], "featured": field(entry, "featured") == "true",
                          "cover": covers.get(key) == name}
    return found


def split_entries(text):
    """(whatever comes first, [each photo's lines]) of a project's YAML."""
    first, *entries = re.split(r"(?m)^(?=- filename:)", text)
    return first, entries


def field(entry, key):
    match = re.search(rf"(?m)^[- ]+{key}:[ \t]*(.*?)[ \t]*$", entry)
    return match[1].strip("\"'") if match else ""


def with_field(entry, key, value):
    """An entry with one field set, or removed when value is None."""
    line = re.compile(rf"(?m)^([- ]) {key}:.*\n?")
    old = line.search(entry)
    if value is None:
        return line.sub("", entry, count=1)
    new = f"{old[1] if old else ' '} {key}: {value}\n"
    if old:
        return entry[:old.start()] + new + entry[old.end():]
    body = entry.rstrip("\n")
    return body + "\n" + new + entry[len(body) + 1:]


def used_places():
    """Every location on the site, most used first."""
    counts = {}
    for name in os.listdir(DATA_DIR):
        if name.endswith(".yml") and not name.startswith("."):
            text = read_text(os.path.join(DATA_DIR, name))
            for raw in map(caption_of, text.splitlines()):
                if raw:
                    counts[raw] = counts.get(raw, 0) + 1
    return sorted(counts, key=lambda p: (-counts[p], p))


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


class NotUploaded(DeskError):
    """Committed here, but GitHub couldn't be reached."""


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
        self.looker = ThreadPoolExecutor(1)  # finds pins, one at a time
        self.looking = set()
        self.site_cache = (None, {})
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

    def site(self):
        """Published photos with the changes waiting on the desk applied."""
        paths = [os.path.join(DATA_DIR, p["key"] + ".yml") for p in projects()]
        stamp = [(p, os.stat(p).st_mtime_ns, os.path.getsize(p)) for p in paths]
        if self.site_cache[0] != stamp:
            self.site_cache = (stamp, read_site())
        edits = self.draft.get("edits", {})
        return {pid: {**p, **edits.get(pid, {}), "changed": pid in edits,
                      "was": {k: p[k] for k in ("project", "location", "date", "featured")}}
                for pid, p in self.site_cache[1].items()}

    def captioned(self):
        """Photos whose captions are being worked on: the draft and changed ones."""
        return self.draft["photos"] + [p for p in self.site().values() if p["changed"]]

    def edit_site(self, ids, changes):
        """Note changes to published photos; they wait for update_site()."""
        self.site()
        edits = self.draft.setdefault("edits", {})
        for pid in ids:
            base = self.site_cache[1].get(pid)
            if not base:
                continue
            if base["cover"] and changes.get("project", base["project"]) != base["project"]:
                raise DeskError(f"{base['filename']} is its project's cover photo, "
                                "so it has to stay there.")
            new = {**edits.get(pid, {}), **{k: changes[k] for k in (
                "project", "location", "date", "featured") if k in changes}}
            new = {k: v for k, v in new.items() if v != base[k]}
            edits.pop(pid, None)
            if new:
                edits[pid] = new
            if "pin" in changes:
                place = new.get("location", base["location"])
                if place:
                    self.draft["places"][place] = changes["pin"]

    def moved_pins(self):
        """{place: pin} on the desk that differ from the site, for published places."""
        saved, used = load_places(), {p["location"] for p in self.site().values()}
        return {place: pin for place, pin in self.draft["places"].items()
                if place in used and saved.get(place) != pin}

    def undo_edits(self):
        with self.lock:
            self.check_editable()
            drafted = {p["location"] for p in self.draft["photos"]}
            for place in self.moved_pins():
                if place not in drafted:
                    del self.draft["places"][place]
            self.draft["edits"] = {}
            self.save()

    def study(self, place):
        """What to do about a caption: {pin, name} or {question} to ask."""
        with self.lock:
            pins = self.pins()
            settled = place in self.draft.setdefault("settled", [])
            others = used_places()
            others += [p["location"] for p in self.captioned()
                       if p["location"] and p["location"] not in others]
        if not settled:
            same = same_place(place, others)
            if same:
                return {"question": {"kind": "same", "suggest": same}}
            fixed = spelling(place, others)
            fixed, pin = street_slip(fixed)
            if fixed != place:
                return {"question": {"kind": "slip", "suggest": fixed, "pin": pin}}
        found = locate(place, pins)
        matches = found["matches"]
        if not matches:
            return {"question": {"kind": "missing", "near": found["near"]}}
        if len(matches) > 1:
            return {"question": {"kind": "which", "choices": matches}}
        if matches[0]["home"]:
            return {"question": {"kind": "home", "choices": matches}}
        return matches[0]

    def find_pin(self, place, again=False):
        """Place a caption's pin, or leave a question about it on the desk."""
        place = " ".join(str(place).split())
        if not caption_parts(place):
            raise DeskError("Type a location first.")
        result = self.study(place)
        with self.lock:
            if place not in {p["location"] for p in [*self.draft["photos"],
                                                      *self.site().values()]}:
                return {}  # the caption was changed meanwhile
            if place in self.pins() and not again:
                return {}  # placed by hand meanwhile
            questions = self.draft.setdefault("questions", {})
            questions.pop(place, None)
            if "question" in result:
                questions[place] = result["question"]
            else:
                self.draft["places"][place] = result["pin"]
            self.save()
        return result

    def look(self, place):
        """Find a new caption's pin in the background."""
        place = " ".join(str(place).split())
        with self.lock:
            if (not caption_parts(place) or place in self.pins() or place in self.looking
                    or place in self.draft.get("questions", {})):
                return
            self.looking.add(place)

        def work():
            try:
                self.find_pin(place)
            except DeskError as e:
                with self.lock:
                    self.draft.setdefault("questions", {})[place] = {
                        "kind": "missing", "error": str(e)}
                    self.save()
            except Exception:
                traceback.print_exc()
            finally:
                with self.lock:
                    self.looking.discard(place)
        self.looker.submit(work)

    def answer(self, place, answer, choice=0):
        """Act on the user's reply to a question about a caption."""
        with self.lock:
            self.check_editable()
            question = self.draft.get("questions", {}).get(place)
            if answer == "right":  # the pin is where it should be
                pin = self.pins().get(place) or {}
                self.settle(f"{place}|{pin.get('lat')}|{pin.get('lng')}")
                self.save()
                return {"place": place}
            if not question:
                raise DeskError("That was already answered.")
            del self.draft["questions"][place]
            if answer == "change":
                new = question["suggest"]
                for p in self.draft["photos"]:
                    if p["location"] == place:
                        p["location"] = new
                self.edit_site([pid for pid, p in self.site().items()
                                if p["changed"] and p["location"] == place],
                               {"location": new})
                self.draft["places"].pop(place, None)
                if question.get("pin") and new not in self.pins():
                    self.draft["places"][new] = question["pin"]
                if self.draft.get("last_location") == place:
                    self.draft["last_location"] = new
                self.settle(new)
                place = new
            elif answer == "keep":
                self.settle(place)
            elif answer == "choose":
                self.draft["places"][place] = question["choices"][choice]["pin"]
            elif answer == "none":
                self.draft["questions"][place] = {"kind": "missing"}
            self.save()
        if answer in ("change", "keep"):
            self.look(place)
        return {"place": place}

    def settle(self, what):
        settled = self.draft.setdefault("settled", [])
        if what not in settled:
            settled.append(what)

    def doubts(self, pins):
        """(questions, odd pins) for the captions now on the desk."""
        used = {p["location"] for p in self.captioned() if p["location"]}
        used |= self.moved_pins().keys()
        settled = self.draft.get("settled", [])
        asked = {place: q for place, q in self.draft.get("questions", {}).items()
                 if place in used and (q["kind"] in ("same", "slip") or place not in pins)}
        odd = {}
        for place in used:
            pin = pins.get(place)
            if pin and f"{place}|{pin['lat']}|{pin['lng']}" not in settled:
                why = odd_pin(place, pin, pins)
                if why:
                    odd[place] = why
        return asked, odd

    # -- captions already on the site

    def check_captions(self):
        """Published captions that look like slips or repeats, with a fix each."""
        counts, shots = {}, {}
        for project in projects():
            path = os.path.join(DATA_DIR, project["key"] + ".yml")
            name = None
            for line in read_text(path).splitlines():
                if m := re.match(r"\s*-?\s*filename:\s*(.+?)\s*$", line):
                    name = m[1].strip("\"'")
                elif place := caption_of(line):
                    counts[place] = counts.get(place, 0) + 1
                    shots.setdefault(place, []).append([project["key"], name])
        order = sorted(counts, key=lambda p: (-counts[p], p))
        found = []
        for i, place in enumerate(order):
            fixed = street_slip(spelling(place, order))[0]
            why = "Looks like a slip"
            same = same_place(fixed, order[:i])
            if same:
                fixed, why = same, ("The new wording is already on "
                                    f"{counts[same]} photo{'s' if counts[same] > 1 else ''}")
            if fixed != place:
                found.append({"place": place, "to": fixed, "why": why,
                              "count": counts[place], "photos": shots[place][:5]})
        return found

    def fix_captions(self, fixes):
        """Change published captions, then commit and upload just that."""
        changes = {}
        for fix in fixes:
            to = " ".join(str(fix["to"]).split())
            if not caption_parts(to):
                raise DeskError("A caption can't be empty.")
            if to != fix["place"]:
                changes[fix["place"]] = to
        if not changes:
            raise DeskError("There's nothing to change.")
        def apply(places, texts, move):
            count = 0
            for old, new in changes.items():
                pin = places.pop(old, None)
                if new not in places:
                    pin = street_slip(new)[1] or pin
                    if pin is not None:
                        places[new] = pin
            for key, text in texts.items():
                lines = text.splitlines(keepends=True)
                for i, line in enumerate(lines):
                    if (old := caption_of(line)) in changes:
                        head = line[:line.index("location:")]
                        lines[i] = (f"{head}location: "
                                    f"{json.dumps(changes[old], ensure_ascii=False)}\n")
                        count += 1
                texts[key] = "".join(lines)
            return count

        count = self.change_site(apply, f"Fix {len(changes)} photo "
                                 f"caption{'s' if len(changes) > 1 else ''}\n")
        return {"captions": len(changes), "photos": count}

    def update_site(self):
        """Apply the waiting changes to published photos, then commit and upload."""
        with self.lock:
            site, edits = self.site(), dict(self.draft.get("edits", {}))
            pins, moved = self.pins(), self.moved_pins()
        edits = {pid: e for pid, e in edits.items() if pid in site}
        if not edits and not moved:
            raise DeskError("There's nothing to update.")
        if any(not site[pid]["location"] or not site[pid]["date"] for pid in edits):
            raise DeskError("Every published photo needs a location and a date.")
        base = self.site_cache[1]

        def apply(places, texts, move):
            sizes = load_sizes()
            parts = {key: split_entries(text) for key, text in texts.items()}
            for pid, edit in edits.items():
                old, new = base[pid], site[pid]
                entries = parts[old["project"]][1]
                at = next(i for i, e in enumerate(entries)
                          if field(e, "filename") == old["filename"])
                entry = entries[at]
                if "location" in edit:
                    entry = with_field(entry, "location",
                                       json.dumps(new["location"], ensure_ascii=False))
                if "date" in edit:
                    entry = with_field(entry, "date", new["date"])
                if "featured" in edit:
                    entry = with_field(entry, "featured", "true" if new["featured"] else None)
                if "project" not in edit:
                    entries[at] = entry
                    continue
                del entries[at]
                target, name = new["project"], old["filename"]
                taken = {n.lower() for n in sizes.setdefault(target, {})}
                stem, ext = os.path.splitext(name)
                n = 2
                while name.lower() in taken:
                    name, n = f"{stem}-{n}{ext}", n + 1
                if name != old["filename"]:
                    entry = with_field(entry, "filename", name)
                there = parts[target][1]
                if there:
                    there[-1] = there[-1].rstrip("\n") + "\n\n"
                there.append(entry.rstrip("\n") + "\n\n")
                sizes[target][name] = sizes[old["project"]].pop(old["filename"])
                for size in SIZES:
                    src = os.path.join(WEB_ROOT, old["project"], size, old["filename"] + ".webp")
                    if os.path.exists(src):
                        move(src, os.path.join(WEB_ROOT, target, size, name + ".webp"))
            for key, (first, entries) in parts.items():
                texts[key] = first + "".join(entries)
            for place in {site[pid]["location"] for pid in edits} | moved.keys():
                if place in pins:
                    places[place] = pins[place]
            save_sizes(sizes)

        count = len(edits)
        what = f"{count} published photo{'s' if count != 1 else ''}" if count else \
            f"{len(moved)} map pin{'s' if len(moved) != 1 else ''}"
        uploaded = None
        try:
            self.change_site(apply, f"Update {what}\n")
        except NotUploaded as e:  # saved here all the same
            uploaded = e
        with self.lock:
            self.draft["edits"] = {pid: e for pid, e in self.draft.get("edits", {}).items()
                                   if e != edits.get(pid)}
            kept = {p["location"] for p in self.captioned()} | self.moved_pins().keys()
            self.draft["places"] = {place: pin for place, pin in
                                    self.draft["places"].items() if place in kept}
            self.save()
        if uploaded:
            raise uploaded
        return {"photos": count, "pins": len(moved)}

    def change_site(self, apply, message):
        """Let apply(places, texts, move) edit the site's data, commit and upload it.

        texts is {project: its YAML}; everything is put back if anything fails.
        """
        with self.lock:
            self.check_editable()
            if self.draft["committed"]:
                raise DeskError("Finish uploading your photos first.")
            self.publishing = {"phase": "working", "step": "check"}
        try:
            if self.sync_main():
                raise DeskError("There are earlier changes on this Mac that aren't "
                                "on GitHub yet. Publish or push those first.")
            files = {p["key"]: os.path.join(DATA_DIR, p["key"] + ".yml") for p in projects()}
            data = [PLACES_PATH, SIZES_PATH, *files.values()]
            if git("status", "--porcelain", "--", *data).strip():
                raise DeskError("Some of the site's photo lists have unsaved edits. "
                                "Commit those first.")
            before = {path: read_text(path) for path in data}
            moves = []

            def move(src, dest):
                if os.path.exists(dest):
                    raise DeskError(f"{os.path.basename(dest)} is already there.")
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                os.rename(src, dest)
                moves.append((src, dest))

            try:
                places, texts = load_places(), {k: before[f] for k, f in files.items()}
                result = apply(places, texts, move)
                write_json(PLACES_PATH, places)
                for key, text in texts.items():
                    with open(files[key], "w", encoding="utf-8") as fh:
                        fh.write(text)
                paths = data + [p for pair in moves for p in pair]
                git("add", "-A", "--", *paths)
                git("commit", "-q", "-F", "-", "--only", "--", *paths, stdin=message)
            except Exception:
                for src, dest in reversed(moves):
                    os.rename(dest, src)
                for path, text in before.items():
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(text)
                subprocess.run(["git", "reset", "-q", "--", *data,
                                *[p for pair in moves for p in pair]],
                               cwd=REPO, capture_output=True)
                raise
            try:
                git("push", "-q", "origin", "main", timeout=600)
            except DeskError as e:
                raise NotUploaded("The changes are saved on this Mac but couldn't be "
                                  f"uploaded. They'll go live with your next publish. {e}")
            return result
        finally:
            self.publishing = {"phase": "idle"}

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
            asked, odd = self.doubts(pins)
            looking = sorted(self.looking)
            published = [{**p, "status": "ready", "picked": False, "duplicate": False,
                          "pin": pins.get(p["location"])} for p in self.site().values()]
            moved = sorted(self.moved_pins())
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
        return {"photos": photos, "published": published, "movedPins": moved,
                "projects": listed, "places": places,
                "publishing": publishing,
                "waiting": waiting, "skipped": self.skipped,
                "storage": storage, "questions": asked, "odd": odd,
                "looking": looking,
                "lastLocation": self.draft.get("last_location", ""),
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
                if changes["location"]:
                    self.draft["last_location"] = changes["location"]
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
            if "project" in changes and photos:
                self.draft["last_project"] = changes["project"]
            if "featured" in changes:
                changes["featured"] = bool(changes["featured"])
            self.edit_site(ids, changes)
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

    @staticmethod
    def sync_main():
        """Make sure main is up to date with GitHub; return commits not uploaded."""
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
        return ahead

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
        ahead = self.sync_main()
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
            kept = {p["location"] for p in self.captioned()} | self.moved_pins().keys()
            self.draft["places"] = {place: pin for place, pin in
                                    self.draft["places"].items() if place in kept}
            self.draft["questions"] = {place: q for place, q in self.draft.get(
                "questions", {}).items() if place in kept}
            self.draft["settled"] = [s for s in self.draft.get("settled", [])
                                     if s.split("|")[0] in kept]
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
            shot = desk.site_cache[1].get(m[1])
            return self.reply_file(os.path.join(
                WEB_ROOT, shot["project"], m[2], shot["filename"] + ".webp") if shot
                else os.path.join(DRAFT_WEB, m[1], m[2], "photo.webp"))
        m = re.fullmatch(r"/published/([\w-]+)/([^/]+)", path)
        if m:
            found = inside(WEB_ROOT, f"{m[1]}/600/{unquote(m[2])}.webp")
            return self.reply_file(found) if found else self.reply(
                404, b"Not found", "text/plain")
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
                self.json(desk.find_pin(body["place"], again=True))
            elif url.path == "/api/look":
                desk.look(body["place"])
                self.json({"ok": True})
            elif url.path == "/api/answer":
                self.json(desk.answer(body["place"], body["answer"],
                                      int(body.get("choice", 0))))
            elif url.path == "/api/update-site":
                self.json(desk.update_site())
            elif url.path == "/api/undo-edits":
                desk.undo_edits()
                self.json({"ok": True})
            elif url.path == "/api/captions":
                self.json({"fixes": desk.check_captions()})
            elif url.path == "/api/fix-captions":
                self.json(desk.fix_captions(body["fixes"]))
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
