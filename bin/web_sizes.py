#!/usr/bin/env python3
"""Make the WebP sizes the site serves, and record each photo's dimensions.

  assets/photography_web/<project>/600/<name>.webp    600px wide (grid)
  assets/photography_web/<project>/1600/<name>.webp   1600px long edge (viewer)
  assets/photography_web/<project>/2560/<name>.webp   2560px long edge (viewer
                                                      on large, sharp screens);
                                                      only when the source is
                                                      larger than 1600px
  _data/photo_sizes.json                              {project: {name: {w, h}}},
                                                      the largest size's pixels

<name> is the photo's original filename, extension included, exactly as in
_data/photography/<project>.yml. EXIF/XMP/IPTC (including GPS) is dropped; the
ICC color profile is kept. Photos are never upscaled.

This is a library used by bin/photo_desk.py and bin/ingest.py. Requires cwebp (`brew install webp`).
"""
import json
import os
import subprocess
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_ROOT = os.path.join(REPO, "assets/photography_web")
SIZES_PATH = os.path.join(REPO, "_data/photo_sizes.json")

GRID_WIDTH = 600
VIEWER_EDGES = (1600, 2560)
QUALITY = {600: "78", 1600: "80", 2560: "82"}


def dims(path):
    out = subprocess.run(["sips", "-g", "pixelWidth", "-g", "pixelHeight", path],
                         capture_output=True, text=True, timeout=30).stdout
    vals = [int(l.split(":")[1]) for l in out.splitlines()
            if l.strip().startswith("pixel") and l.split(":")[1].strip().isdigit()]
    return (vals[0], vals[1]) if len(vals) == 2 else None


def web_path(project, size, name, root=WEB_ROOT):
    return os.path.join(root, project, str(size), name + ".webp")


def fit(w, h, edge):
    """(w, h) scaled down so the long edge is at most `edge`."""
    scale = min(1, edge / max(w, h))
    return max(1, round(w * scale)), max(1, round(h * scale))


def _run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"{cmd[0]} failed")


def make_web_sizes(src, project, name, rotate_deg=0, root=WEB_ROOT):
    """Write every web size for one photo; return its {w, h} record."""
    with tempfile.TemporaryDirectory() as tmp:
        if rotate_deg or not src.lower().endswith((".jpg", ".jpeg", ".png")):
            # cwebp ignores EXIF rotation and can't read HEIC
            upright = os.path.join(tmp, "upright.png")
            _run(["sips", "-s", "format", "png", "-r", str(rotate_deg),
                  src, "--out", upright])
            src = upright
        size = dims(src)
        if not size:
            raise RuntimeError(f"unreadable image: {src}")
        w, h = size

        targets = {GRID_WIDTH: (min(w, GRID_WIDTH),
                                round(h * min(1, GRID_WIDTH / w)))}
        for i, edge in enumerate(VIEWER_EDGES):
            if i == 0 or max(w, h) > VIEWER_EDGES[i - 1]:
                targets[edge] = fit(w, h, edge)

        for edge, (tw, th) in targets.items():
            dest = web_path(project, edge, name, root)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            part = dest + ".part"
            cmd = ["cwebp", "-quiet", "-m", "6", "-sharp_yuv",
                   "-metadata", "icc", "-q", QUALITY[edge]]
            if (tw, th) != (w, h):
                cmd += ["-resize", str(tw), str(th)]
            _run(cmd + [src, "-o", part])
            os.replace(part, dest)
            if dims(dest) != (tw, th):
                raise RuntimeError(f"{dest} failed verification")
        tw, th = targets[max(targets)]
        return {"w": tw, "h": th}


def make_proof(src, project, name, rotate_deg=0, root=WEB_ROOT):
    """Quick 600 and 1600 versions for choosing photos; not good enough to publish."""
    with tempfile.TemporaryDirectory() as tmp:
        small = os.path.join(tmp, "small.jpg")
        _run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "90",
              "-r", str(rotate_deg), "-Z", "1600", src, "--out", small])
        size = dims(small)
        if not size:
            raise RuntimeError(f"unreadable image: {src}")
        for edge in (GRID_WIDTH, VIEWER_EDGES[0]):
            dest = web_path(project, edge, name, root)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            cmd = ["cwebp", "-quiet", "-m", "1", "-metadata", "icc", "-q", "80"]
            if size[0] > edge == GRID_WIDTH:
                cmd += ["-resize", str(edge), "0"]
            _run(cmd + [small, "-o", dest + ".part"])
            os.replace(dest + ".part", dest)


def load_sizes():
    if not os.path.exists(SIZES_PATH):
        return {}
    with open(SIZES_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def save_sizes(sizes):
    part = SIZES_PATH + ".part"
    with open(part, "w", encoding="utf-8") as fh:
        json.dump(sizes, fh, indent=1, sort_keys=True, ensure_ascii=False)
        fh.write("\n")
    os.replace(part, SIZES_PATH)
