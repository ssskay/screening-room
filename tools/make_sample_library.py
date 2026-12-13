#!/usr/bin/env python3
"""Make a small sample library of invented videos for trying Screening Room, with no downloads.

    python3 tools/make_sample_library.py [folder] [--force]

Everything is drawn by ffmpeg's built-in test sources (colour gradients, test patterns, fractals, cellular
patterns) with a title drawn on top. Folder defaults to sample-library/ next to screening_room.py.
It makes 3 series and 2 standalone videos: one video in two parts, one HEVC file, one MKV that doesn't play in
browsers, one with .srt subtitles, one with chapters.json, a series poster, and a few info.json files.
All names and people are made up. Needs ffmpeg with libx264 (libx265 for the HEVC file; skipped without it).
Titles are drawn with a small built-in pixel font, so ffmpeg doesn't need its text filter.
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EXTRA_BIN = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

# 5x7 pixel font: each glyph is 7 rows of 5 bits.
FONT = {
    "A": "01110 10001 10001 11111 10001 10001 10001", "B": "11110 10001 10001 11110 10001 10001 11110",
    "C": "01110 10001 10000 10000 10000 10001 01110", "D": "11110 10001 10001 10001 10001 10001 11110",
    "E": "11111 10000 10000 11110 10000 10000 11111", "F": "11111 10000 10000 11110 10000 10000 10000",
    "G": "01110 10001 10000 10111 10001 10001 01111", "H": "10001 10001 10001 11111 10001 10001 10001",
    "I": "01110 00100 00100 00100 00100 00100 01110", "J": "00111 00010 00010 00010 00010 10010 01100",
    "K": "10001 10010 10100 11000 10100 10010 10001", "L": "10000 10000 10000 10000 10000 10000 11111",
    "M": "10001 11011 10101 10101 10001 10001 10001", "N": "10001 10001 11001 10101 10011 10001 10001",
    "O": "01110 10001 10001 10001 10001 10001 01110", "P": "11110 10001 10001 11110 10000 10000 10000",
    "Q": "01110 10001 10001 10001 10101 10010 01101", "R": "11110 10001 10001 11110 10100 10010 10001",
    "S": "01111 10000 10000 01110 00001 00001 11110", "T": "11111 00100 00100 00100 00100 00100 00100",
    "U": "10001 10001 10001 10001 10001 10001 01110", "V": "10001 10001 10001 10001 10001 01010 00100",
    "W": "10001 10001 10001 10101 10101 10101 01010", "X": "10001 10001 01010 00100 01010 10001 10001",
    "Y": "10001 10001 01010 00100 00100 00100 00100", "Z": "11111 00001 00010 00100 01000 10000 11111",
    "0": "01110 10001 10011 10101 11001 10001 01110", "1": "00100 01100 00100 00100 00100 00100 01110",
    "2": "01110 10001 00001 00010 00100 01000 11111", "3": "11110 00001 00001 01110 00001 00001 11110",
    "4": "00010 00110 01010 10010 11111 00010 00010", "5": "11111 10000 11110 00001 00001 10001 01110",
    "6": "00110 01000 10000 11110 10001 10001 01110", "7": "11111 00001 00010 00100 01000 01000 01000",
    "8": "01110 10001 10001 01110 10001 10001 01110", "9": "01110 10001 10001 01111 00001 00010 01100",
    " ": "00000 00000 00000 00000 00000 00000 00000", "-": "00000 00000 00000 11111 00000 00000 00000",
    "&": "01100 10010 10100 01000 10101 10010 01101", "'": "00100 00100 01000 00000 00000 00000 00000",
    ":": "00000 01100 01100 00000 01100 01100 00000", ".": "00000 00000 00000 00000 00000 01100 01100",
    ",": "00000 00000 00000 00000 01100 00100 01000", "?": "01110 10001 00001 00010 00100 00000 00100",
    "/": "00001 00010 00010 00100 01000 01000 10000",
}


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def png(path: Path, w: int, h: int, pixels: bytearray) -> None:
    """Write an RGBA PNG with the standard library only."""
    def chunk(kind, data):
        c = kind + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + bytes(pixels[y * w * 4:(y + 1) * w * 4]) for y in range(h))
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
                     + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def text_png(path: Path, w: int, h: int, lines, band=(10, 10, 12, 170), fill=None) -> None:
    """A full-frame PNG: transparent (or `fill`), with a dark band at the bottom holding the lines of text."""
    px = bytearray((fill or (0, 0, 0, 0)) * (w * h))
    scale = max(3, w // 200)
    small = max(2, scale * 2 // 3)
    sizes = [scale] + [small] * (len(lines) - 1)
    line_h = [7 * s + 3 * s for s in sizes]
    band_h = sum(line_h) + 4 * scale
    y0 = int(h * 0.30)   # upper middle: clear of card badges, the play mark and the player controls
    for y in range(max(0, y0), min(h, y0 + band_h)):
        for x in range(0, w):
            i = (y * w + x) * 4
            px[i:i + 4] = bytes(band)
    y = y0 + 2 * scale
    for text, s in zip(lines, sizes):
        x = w // 20
        for ch in text.upper():
            g = FONT.get(ch, FONT["?"]).split()
            for gy, row in enumerate(g):
                for gx, bit in enumerate(row):
                    if bit == "1":
                        for yy in range(y + gy * s, y + gy * s + s):
                            for xx in range(x + gx * s, x + gx * s + s):
                                if 0 <= xx < w and 0 <= yy < h:
                                    i = (yy * w + xx) * 4
                                    px[i:i + 4] = b"\xf2\xf0\xec\xff"
            x += 6 * s
        y += 7 * s + 3 * s
    png(path, w, h, px)


# (folder or "", file name, size, seconds, lavfi source, codec, sine Hz, title lines)
CLIPS = [
    ("Garden Club Talks 2024", "2024-03-14 Soil Basics.mp4", "1280x720", 24,
     "gradients=size=1280x720:rate=25:c0=0x2e5d34:c1=0x6b4f2a:c2=0x1f3b26:speed=0.015", "h264", 220,
     ["Soil Basics", "Garden Club Talks 2024"]),
    ("Garden Club Talks 2024", "2024-05-09 Seed Saving.mp4", "1280x720", 30,
     "testsrc2=size=1280x720:rate=25", "h264", 262, ["Seed Saving", "Garden Club Talks 2024"]),
    ("Garden Club Talks 2024", "2024-07-11 Pruning Fruit Trees.mp4", "1280x720", 36,
     "mandelbrot=size=1280x720:rate=15", "h264", 294, ["Pruning Fruit Trees", "Garden Club Talks 2024"]),
    ("Garden Club Talks 2024", "2024-09-12 Composting Q&A.mkv", "1280x720", 22,
     "cellauto=size=1280x720:rate=25:rule=110", "h264", 330, ["Composting Q&A", "Garden Club Talks 2024"]),
    ("Family Trip to the Coast", "2023-08-02 Day 1 Arrival.mp4", "1920x1080", 25,
     "gradients=size=1920x1080:rate=25:c0=0x16425b:c1=0x2f7d95:c2=0xd9c9a3:speed=0.02", "h264", 349,
     ["Day 1: Arrival", "Family Trip to the Coast"]),
    ("Family Trip to the Coast", "2023-08-03 Day 2 Lighthouse.mp4", "1280x720", 26,
     "life=size=1280x720:rate=25:mold=10:ratio=0.12:death_color=0x1b3a4b:life_color=0xe8d9a0", "hevc", 392,
     ["Day 2: Lighthouse", "Family Trip to the Coast"]),
    ("Family Trip to the Coast", "2023-08-04 Day 3 Tide Pools part 1.mp4", "1280x720", 20,
     "gradients=size=1280x720:rate=25:c0=0x0f5257:c1=0x4fb0a5:speed=0.03", "h264", 440,
     ["Day 3: Tide Pools", "Part 1"]),
    ("Family Trip to the Coast", "2023-08-04 Day 3 Tide Pools part 2.mp4", "1280x720", 20,
     "gradients=size=1280x720:rate=25:c0=0x3d2f5b:c1=0x4fb0a5:speed=0.03", "h264", 494,
     ["Day 3: Tide Pools", "Part 2"]),
    ("Community Choir Concerts", "2023-04-22 Spring Concert.mp4", "640x480", 30,
     "smptebars=size=640x480:rate=25", "h264", 523, ["Spring Concert", "Community Choir"]),
    ("Community Choir Concerts", "2023-12-09 Winter Concert.mp4", "1280x720", 32,
     "gradients=size=1280x720:rate=25:c0=0x1d2440:c1=0x8a9bb8:c2=0xf5f1e6:speed=0.01", "h264", 587,
     ["Winter Concert", "Community Choir"]),
    ("Community Choir Concerts", "2024-04-20 Spring Concert.mp4", "1280x720", 28,
     "testsrc2=size=1280x720:rate=25:alpha=0", "h264", 659, ["Spring Concert 2024", "Community Choir"]),
    ("", "Backyard Telescope Night.mp4", "1280x720", 40,
     "mandelbrot=size=1280x720:rate=15:start_scale=2:end_scale=0.5", "h264", 196, ["Backyard Telescope Night"]),
    ("", "Kitchen Table Bread Demo.mp4", "1280x720", 25,
     "gradients=size=1280x720:rate=25:c0=0x7a4a1e:c1=0xe0b56a:speed=0.02", "h264", 247, ["Kitchen Table Bread Demo"]),
]

SIDECARS = {
    "Garden Club Talks 2024/info.json": {
        "title": "Garden Club Talks 2024", "place": "Community garden shed", "tags": ["gardening", "talks"],
        "people": [{"name": "Wren Halloway", "role": "Host"}],
        "notes": "Monthly talks recorded at the garden club. Bring questions to the next one."},
    "Garden Club Talks 2024/2024-03-14 Soil Basics.info.json": {
        "people": [{"name": "Tobias Fennimore", "role": "Speaker"}], "tags": ["soil"],
        "notes": "How to read your soil, and what to add before spring planting."},
    "Garden Club Talks 2024/2024-05-09 Seed Saving.info.json": {
        "people": [{"name": "Juniper Okafor", "role": "Speaker"}], "tags": ["seeds"]},
    "Garden Club Talks 2024/2024-07-11 Pruning Fruit Trees.info.json": {
        "people": [{"name": "Elsie Marchetti", "role": "Speaker"}], "tags": ["trees"]},
    "Garden Club Talks 2024/2024-09-12 Composting Q&A.info.json": {
        "people": [{"name": "Tobias Fennimore", "role": "Panelist"}, {"name": "Juniper Okafor", "role": "Panelist"}],
        "tags": ["compost"]},
    "Family Trip to the Coast/info.json": {
        "title": "Family Trip to the Coast", "place": "The coast", "tags": ["family", "travel"],
        "notes": "Three days by the sea in August 2023."},
    "Family Trip to the Coast/2023-08-04 Day 3 Tide Pools.info.json": {
        "people": [{"name": "Marisol Quenby", "role": "Filming"}], "tags": ["beach"]},
    "Community Choir Concerts/info.json": {
        "title": "Community Choir Concerts", "place": "Town hall", "tags": ["music", "choir"],
        "people": [{"name": "Dev Kaplan-Ruiz", "role": "Director"}], "poster": "poster.png"},
    "Community Choir Concerts/2023-12-09 Winter Concert.info.json": {
        "people": [{"name": "Hollis Varga", "role": "Piano"}]},
    "Backyard Telescope Night.info.json": {
        "date": "2024-10-05", "place": "Back garden", "people": [{"name": "Marisol Quenby", "role": "Narrator"}],
        "tags": ["astronomy"], "notes": "A clear night and a borrowed telescope."},
}

SRT = """1
00:00:01,000 --> 00:00:05,000
Welcome to the garden club.

2
00:00:05,500 --> 00:00:11,000
Tonight is about saving seeds from this year's plants.

3
00:00:12,000 --> 00:00:18,000
Start with the healthiest plants, and let the pods dry on the stem.

4
00:00:19,000 --> 00:00:28,000
Label every envelope with the plant and the date.
"""

CHAPTERS = {"chapters": [
    {"time": "0:00", "title": "Welcome"},
    {"time": "0:08", "title": "Tools"},
    {"time": "0:17", "title": "Where to cut"},
    {"time": "0:28", "title": "Questions"},
]}


def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    force = "--force" in sys.argv
    out = Path(args[0]).expanduser().resolve() if args else ROOT / "sample-library"
    ffmpeg = shutil.which("ffmpeg") or shutil.which("ffmpeg", path=EXTRA_BIN)
    if not ffmpeg:
        print("ffmpeg isn't installed. Install it (for example with Homebrew: brew install ffmpeg) and run this again.")
        return 1
    enc = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    has265 = "libx265" in enc
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / ".titles"
    tmp.mkdir(exist_ok=True)
    shown = out.relative_to(ROOT) if out.is_relative_to(ROOT) else out.name
    log(f"making the sample library in {shown}/")
    t0, made = time.time(), 0
    for folder, name, size, secs, src, codec, hz, lines in CLIPS:
        d = out / folder if folder else out
        d.mkdir(parents=True, exist_ok=True)
        target = d / name
        if target.exists() and not force:
            log(f"already there: {target.relative_to(out)}")
            continue
        if codec == "hevc" and not has265:
            log(f"skipped (this ffmpeg has no libx265): {name}")
            continue
        w, h = (int(x) for x in size.split("x"))
        title = tmp / (Path(name).stem + ".png")
        text_png(title, w, h, lines)
        vcodec = (["-c:v", "libx265", "-preset", "fast", "-crf", "36", "-tag:v", "hvc1", "-x265-params", "log-level=error"]
                  if codec == "hevc" else ["-c:v", "libx264", "-preset", "veryfast", "-crf", "30"])
        cmd = [ffmpeg, "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", src, "-loop", "1", "-i", str(title),
               "-f", "lavfi", "-i", f"sine=frequency={hz}:sample_rate=44100",
               "-filter_complex", "[0:v][1:v]overlay=0:0,format=yuv420p[v]", "-map", "[v]", "-map", "2:a",
               *vcodec, "-c:a", "aac", "-b:a", "96k", "-t", str(secs)]
        if target.suffix == ".mp4":
            cmd += ["-movflags", "+faststart"]
        cmd.append(str(target))
        t1 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            log(f"FAILED {name}: {r.stderr.strip()[:400]}")
            continue
        made += 1
        log(f"made {target.relative_to(out)} ({target.stat().st_size // 1024} KB, {time.time() - t1:.1f}s)")
    for rel, data in SIDECARS.items():
        (out / rel).parent.mkdir(parents=True, exist_ok=True)
        (out / rel).write_text(json.dumps(data, indent=2) + "\n", "utf-8")
    (out / "Garden Club Talks 2024" / "2024-05-09 Seed Saving.en.srt").write_text(SRT, "utf-8")
    (out / "Garden Club Talks 2024" / "2024-07-11 Pruning Fruit Trees.chapters.json").write_text(json.dumps(CHAPTERS, indent=2) + "\n", "utf-8")
    poster = out / "Community Choir Concerts" / "poster.png"
    if force or not poster.exists():
        text_png(poster, 960, 540, ["Community Choir", "Concerts"], band=(0, 0, 0, 0), fill=(58, 36, 72, 255))
    log(f"done: {made} videos made, sidecars written, {time.time() - t0:.1f}s. "
        "Point media_folder in config.json at this folder and run Rebuild index.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
