#!/usr/bin/env python3
"""Generates windows/cybertron.ico (the shortcut icon) with the standard library only.

    python3 windows/make-icon.py [output.ico]
    python3 windows/make-icon.py --png SIZE output.png   (one square PNG; mac/make-icon.sh uses 1024)

The icon is the Cybertron mark: a cyan diamond with an orange core on a dark
tile. Each size is stored as a PNG entry (supported by Windows Vista and later).
The generated file is committed; re-run this only to change the artwork.
"""
import math
import os
import struct
import sys
import zlib

SIZES = (256, 64, 48, 32, 16)
BG = (5, 7, 10)
CYAN = (0, 229, 255)
ORANGE = (255, 138, 0)


def clamp01(value):
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else value


def blend(dst, src, alpha):
    return tuple(dst[i] * (1.0 - alpha) + src[i] * alpha for i in range(3))


def sample(u, v):
    """Colour + alpha at normalised coordinates (-1..1). Returns (r, g, b, a)."""
    # rounded tile
    radius = 0.22
    qx, qy = abs(u) - (0.94 - radius), abs(v) - (0.94 - radius)
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0)) + min(max(qx, qy), 0.0) - radius
    alpha = clamp01(0.5 - outside * 60.0)
    if alpha <= 0.0:
        return (0.0, 0.0, 0.0, 0.0)
    colour = tuple(float(c) for c in BG)
    # faint grid
    for coord in (u, v):
        cell = abs(((coord + 1.0) * 3.0) % 1.0 - 0.5)
        colour = blend(colour, CYAN, 0.10 * clamp01((cell - 0.46) * 40.0))
    # tile border
    colour = blend(colour, CYAN, 0.55 * clamp01(1.0 - abs(outside + 0.035) * 45.0))
    # diamonds (L1 distance) with glow
    dist = abs(u) + abs(v)
    colour = blend(colour, CYAN, 0.35 * clamp01(1.0 - abs(dist - 0.62) * 5.0))
    colour = blend(colour, CYAN, clamp01(1.0 - (abs(dist - 0.62) - 0.035) * 40.0))
    colour = blend(colour, CYAN, 0.45 * clamp01(1.0 - (abs(dist - 0.36) - 0.018) * 40.0))
    # core
    core = math.hypot(u, v)
    colour = blend(colour, ORANGE, 0.5 * clamp01(1.0 - (core - 0.09) * 9.0))
    colour = blend(colour, ORANGE, clamp01(1.0 - (core - 0.085) * 50.0))
    return (colour[0], colour[1], colour[2], alpha * 255.0)


def render(size):
    ss = 3 if size >= 64 else 4
    rows = []
    for y in range(size):
        row = bytearray([0])  # PNG filter type 0
        for x in range(size):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sy in range(ss):
                for sx in range(ss):
                    u = ((x + (sx + 0.5) / ss) / size) * 2.0 - 1.0
                    v = ((y + (sy + 0.5) / ss) / size) * 2.0 - 1.0
                    r, g, b, a = sample(u, v)
                    acc[0] += r * a
                    acc[1] += g * a
                    acc[2] += b * a
                    acc[3] += a
            count = ss * ss
            if acc[3] > 0:
                row += bytes(
                    (
                        int(round(acc[0] / acc[3])),
                        int(round(acc[1] / acc[3])),
                        int(round(acc[2] / acc[3])),
                        int(round(acc[3] / count)),
                    )
                )
            else:
                row += b"\x00\x00\x00\x00"
        rows.append(bytes(row))
    return b"".join(rows)


def png(size):
    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(render(size), 9))
        + chunk(b"IEND", b"")
    )


def ico(images):
    out = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    for size, data in images:
        dim = 0 if size >= 256 else size
        out += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    for _, data in images:
        out += data
    return out


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "--png":
        size = int(sys.argv[2])
        with open(sys.argv[3], "wb") as handle:
            handle.write(png(size))
        print("wrote %s (%d px)" % (sys.argv[3], size))
        return
    target = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "cybertron.ico")
    images = [(size, png(size)) for size in SIZES]
    with open(target, "wb") as handle:
        handle.write(ico(images))
    print("wrote %s (%d bytes)" % (target, os.path.getsize(target)))


if __name__ == "__main__":
    main()
