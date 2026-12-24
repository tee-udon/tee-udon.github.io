#!/usr/bin/env python3
"""One-export photo pipeline: full-res picks in, grid + display + YAML stub out.

You export each photo from Lightroom exactly once (full resolution, into the
usual dated shoot folder). This tool takes your picks and generates everything
the site needs:

  assets/photography_web/<project>/<size>/      WebP at 600, 1600 and 2560px
                                                (see bin/web_sizes.py)
  _data/photo_sizes.json                        the photo's pixel dimensions
  _data/photography/<project>.yml               stub entry with the capture
                                                date from EXIF and a blank
                                                location for `bin/photos
                                                caption` to fill

All generated files have EXIF/XMP/IPTC stripped (several iPhone exports carry
GPS coordinates; the ICC color profile is kept) and EXIF rotation baked into
the pixels.

Usage:
    python3 bin/ingest.py                      # inbox mode (see below)
    python3 bin/ingest.py <project> <file|dir ...>
    python3 bin/ingest.py --dry ...            # preview only

Inbox mode processes everything staged under /Volumes/T7/Pictures/picks/
(one subfolder per project -- created automatically, drag picks in with
Finder) and deletes each staged copy after verifying the generated files.
Path mode never deletes sources.

After ingesting, run:  bundle exec ruby bin/photos caption <project>
"""
import json
import os
import re
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from web_sizes import dims, load_sizes, make_web_sizes, save_sizes

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO, "_data/photography")
INBOX = "/Volumes/T7/Pictures/picks"

PLACEHOLDER_DATE = "2026-01-01"  # bin/photos' placeholder; fix-dates targets it
SOURCE_EXTS = (".jpg", ".jpeg", ".png", ".heic")
# EXIF orientation -> degrees clockwise to bake in (mirrored variants warned)
ORIENT_ROTATE = {3: 180, 6: 90, 8: 270}


def _load_tiff(path):
    """(data, offset, endian) of a photo's EXIF TIFF block, or None."""
    with open(path, "rb") as fh:
        if path.lower().endswith(".heic"):
            data = fh.read()  # HEIC keeps EXIF anywhere in the file
        else:
            data = fh.read(256 * 1024)
    at = -1
    while True:
        at = data.find(b"Exif\x00\x00", at + 1)
        if at < 0:
            return None
        head = data[at + 6:at + 10]
        if head in (b"II*\x00", b"MM\x00*"):
            return data, at + 6, "<" if head[:2] == b"II" else ">"


def _ifd(data, t, endian, offset):
    """{tag: position of its value field} for one IFD."""
    at = t + offset
    n = struct.unpack_from(endian + "H", data, at)[0]
    return {struct.unpack_from(endian + "H", data, at + 2 + k * 12)[0]:
            at + 2 + k * 12 + 8 for k in range(n)}


def read_orientation(path):
    """EXIF-style orientation of a JPEG or HEIC (1 if absent/unreadable)."""
    try:
        if path.lower().endswith(".heic"):
            # HEIC viewers follow the irot box (quarter turns counter-clockwise)
            with open(path, "rb") as fh:
                data = fh.read(256 * 1024)
            at = data.find(b"irot")
            return {1: 8, 2: 3, 3: 6}.get(data[at + 4] & 3, 1) if at >= 0 else 1
        found = _load_tiff(path)
        if found:
            data, t, endian = found
            first = struct.unpack_from(endian + "I", data, t + 4)[0]
            at = _ifd(data, t, endian, first).get(0x0112)
            if at:
                return struct.unpack_from(endian + "H", data, at)[0]
    except (struct.error, IndexError):
        pass
    return 1


def exif_date(path):
    """Capture date (EXIF DateTimeOriginal) as YYYY-MM-DD, or None.

    sips' `creation` property and Spotlight are deliberately NOT used:
    Lightroom exports carry the export timestamp there, and Spotlight falls
    back to the filesystem date, which would stamp a plausible-but-wrong date.
    """
    try:
        found = _load_tiff(path)
        if not found:
            return None
        data, t, endian = found
        first = struct.unpack_from(endian + "I", data, t + 4)[0]
        sub = _ifd(data, t, endian, first).get(0x8769)
        if not sub:
            return None
        sub = struct.unpack_from(endian + "I", data, sub)[0]
        at = _ifd(data, t, endian, sub).get(0x9003)
        if not at:
            return None
        off = t + struct.unpack_from(endian + "I", data, at)[0]
        m = re.match(rb"(\d{4}):(\d{2}):(\d{2})", data[off:off + 10])
        return "-".join(g.decode() for g in m.groups()) if m else None
    except (struct.error, IndexError):
        return None


def filename_date(name):
    """Date embedded in phone-style filenames (IMG_YYYYMMDD_HHMMSS)."""
    m = re.search(r"(\d{4})(\d{2})(\d{2})_\d{6}", name)
    if m and 2000 <= int(m.group(1)) <= 2100:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def yaml_entry(project, filename, date, location="", featured=False):
    """Append a photo's entry (unless present). A blank location is a stub."""
    path = os.path.join(DATA_DIR, f"{project}.yml")
    content = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        if re.search(rf"^- filename:\s*{re.escape(filename)}\s*$",
                     content, re.MULTILINE):
            return False
    sep = "" if not content or content.endswith("\n\n") else \
          "\n" if content.endswith("\n") else "\n\n"
    quoted = json.dumps(location, ensure_ascii=False)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{sep}- filename: {filename}\n  location: {quoted}\n"
                 f"  date: {date}\n" + ("  featured: true\n" if featured else ""))
    return True


def ingest_one(project, src, dry=False, delete_after=False):
    name = os.path.basename(src)
    stem, ext = os.path.splitext(name)
    if ext.lower() not in (".jpg", ".jpeg"):
        name = stem + ".jpg"

    sizes = load_sizes()
    if name in sizes.get(project, {}):
        print(f"  skip {project}/{name}: already in portfolio")
        return False

    d = dims(src)
    if not d:
        print(f"  skip {project}/{name}: unreadable image")
        return False
    long_edge = max(d)

    date = exif_date(src) or filename_date(name) or PLACEHOLDER_DATE
    orientation = read_orientation(src)
    rotate_deg = ORIENT_ROTATE.get(orientation, 0)
    if orientation in (2, 4, 5, 7):
        print(f"  warn {project}/{name}: mirrored EXIF orientation "
              f"{orientation}, check the result visually")

    if dry:
        print(f"  would ingest {project}/{name}: {long_edge}px source, "
              f"date {date}"
              f"{' (placeholder)' if date == PLACEHOLDER_DATE else ''}")
        return True

    # raises (keeping the staged source) unless every size verifies
    sizes.setdefault(project, {})[name] = make_web_sizes(
        src, project, name, rotate_deg)
    save_sizes(sizes)
    stub_added = yaml_entry(project, name, date)
    if delete_after:
        os.remove(src)

    print(f"  ingested {project}/{name} "
          f"(date {date}"
          f"{', yaml stub' if stub_added else ''})")
    return True


def known_projects():
    return sorted(
        os.path.splitext(f)[0] for f in os.listdir(DATA_DIR)
        if f.endswith(".yml") and not f.startswith("."))


def source_files(path):
    if os.path.isdir(path):
        return [os.path.join(path, f) for f in sorted(os.listdir(path))
                if not f.startswith(".")
                and os.path.splitext(f)[1].lower() in SOURCE_EXTS]
    return [path]


def main():
    dry = "--dry" in sys.argv
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    count = 0

    if not args:
        # inbox mode
        os.makedirs(INBOX, exist_ok=True)
        for p in known_projects():
            os.makedirs(os.path.join(INBOX, p), exist_ok=True)
        staged = []
        for p in sorted(os.listdir(INBOX)):
            pdir = os.path.join(INBOX, p)
            if not os.path.isdir(pdir):
                continue
            if p not in known_projects():
                files = source_files(pdir)
                if files:
                    print(f"  warn: unknown project '{p}' in inbox "
                          f"({len(files)} file(s) NOT ingested)")
                continue
            staged.extend((p, f) for f in source_files(pdir))
        if not staged:
            print(f"inbox empty -- drag full-res picks into {INBOX}/<project>/")
            return
        for project, src in staged:
            if ingest_one(project, src, dry=dry, delete_after=True):
                count += 1
    else:
        project = args[0]
        if project not in known_projects():
            sys.exit(f"unknown project '{project}' -- known: "
                     f"{', '.join(known_projects())}")
        if len(args) < 2:
            sys.exit("usage: python3 bin/ingest.py <project> <file|dir ...>")
        for arg in args[1:]:
            if not os.path.exists(arg):
                sys.exit(f"no such file: {arg}")
            for src in source_files(arg):
                if ingest_one(project, src, dry=dry, delete_after=False):
                    count += 1

    if count and not dry:
        print(f"\n{count} photo(s) ingested. Next: "
              "bundle exec ruby bin/photos caption")


if __name__ == "__main__":
    main()
