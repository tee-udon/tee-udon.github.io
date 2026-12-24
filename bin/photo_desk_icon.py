#!/usr/bin/env python3
"""Draw the Photo Desk icon (a print on a dark table) as a 512px PNG."""
import struct
import sys
import zlib

N = 512


def cover(x, y, box, r):
    """0..1 coverage of a rounded rectangle at a pixel, with soft edges."""
    x0, y0, x1, y1 = box
    dx = max(x0 + r - x, x - (x1 - r), 0)
    dy = max(y0 + r - y, y - (y1 - r), 0)
    return min(1, max(0, r - (dx * dx + dy * dy) ** .5 + .5))


def mix(a, b, t):
    return tuple(p + (q - p) * t for p, q in zip(a, b))


rows = []
for y in range(N):
    row = bytearray([0])
    for x in range(N):
        alpha = cover(x, y, (40, 40, 472, 472), 96)
        c = (38, 40, 44)
        c = mix(c, (250, 249, 245), cover(x, y, (126, 106, 386, 406), 10))
        window = cover(x, y, (146, 126, 366, 336), 3)
        scene = mix((240, 176, 112), (222, 104, 72), min(1, max(0, (y - 126) / 160)))
        sun = min(1, max(0, 34 - ((x - 300) ** 2 + (y - 206) ** 2) ** .5 + .5))
        scene = mix(scene, (255, 236, 196), sun)
        hill = 268 - 46 * max(0, 1 - ((x - 205) / 95) ** 2)
        scene = mix(scene, (40, 62, 82), min(1, max(0, y - hill + .5)))
        c = mix(c, scene, window)
        row += bytes(int(v + .5) for v in c) + bytes([int(alpha * 255 + .5)])
    rows.append(bytes(row))


def chunk(kind, data):
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))


with open(sys.argv[1], "wb") as fh:
    fh.write(b"\x89PNG\r\n\x1a\n"
             + chunk(b"IHDR", struct.pack(">IIBBBBB", N, N, 8, 6, 0, 0, 0))
             + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
             + chunk(b"IEND", b""))
