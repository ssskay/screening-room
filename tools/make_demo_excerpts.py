#!/usr/bin/env python3
"""Make the rest of the demo library from the films tools/fetch_demo_films.py downloaded (no more downloads).

    python3 tools/make_demo_excerpts.py [--force]

- demo-films/Excerpts/: 8 excerpts of 60 to 90 seconds at different points in the films, as a second series.
  Each is titled "<Film>: excerpt at <m:ss>" and carries the film's credit line and a tag with the film's name.
- demo-films/Blender Open Movies/Elephants Dream in two parts part 1.mp4 and part 2.mp4: the film cut in half,
  so the site shows a video in parts and moves from part 1 to part 2 by itself.
- demo-films/Blender Open Movies/Big Buck Bunny.chapters.json: chapter titles describing what is on screen at
  each time (written after looking at frames at those times).
Cuts are stream copies (ffmpeg -c copy), so nothing is re-encoded; each cut starts at the keyframe before the
asked time, so it can start a moment early.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FILMS = ROOT / "demo-films" / "Blender Open Movies"
EXC = ROOT / "demo-films" / "Excerpts"
EXTRA_BIN = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

EXCERPTS = [  # film, start (seconds), length (seconds)
    ("Big Buck Bunny", 25, 75), ("Big Buck Bunny", 245, 90), ("Big Buck Bunny", 395, 80),
    ("Elephants Dream", 120, 70), ("Elephants Dream", 400, 85),
    ("Tears of Steel", 90, 75), ("Tears of Steel", 320, 90), ("Tears of Steel", 520, 60),
]
TWO_PARTS = "Elephants Dream"
CHAPTERS_FILM = "Big Buck Bunny"
CHAPTERS = [  # checked against frames taken at each time
    ("0:00", "Meadow and sky"), ("0:25", "The burrow under the tree"), ("1:00", "The bunny wakes up"),
    ("2:30", "A rodent with a nut"), ("4:10", "The bunny gets angry"), ("5:50", "In the forest"),
    ("6:40", "The flying squirrel"), ("7:30", "Over the spikes"), ("8:20", "End credits"),
]


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def mmss(s: int) -> str:
    return f"{s // 60}:{s % 60:02d}"


def cut(ffmpeg: str, src: Path, dest: Path, start: float, length: float | None) -> bool:
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-y", "-ss", f"{start:.2f}", "-i", str(src)]
    if length:
        cmd += ["-t", f"{length:.2f}"]
    cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-movflags", "+faststart", str(dest)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        log(f"FAILED {dest.name}: {r.stderr.strip()[:300]}")
        return False
    log(f"made {dest.relative_to(ROOT)} ({dest.stat().st_size / 1e6:.1f} MB)")
    return True


def duration(ffprobe: str, p: Path) -> float:
    r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(p)],
                       capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def main() -> int:
    force = "--force" in sys.argv
    ffmpeg = shutil.which("ffmpeg") or shutil.which("ffmpeg", path=EXTRA_BIN)
    ffprobe = shutil.which("ffprobe") or shutil.which("ffprobe", path=EXTRA_BIN)
    if not (ffmpeg and ffprobe):
        print("ffmpeg isn't installed. Install it (for example with Homebrew: brew install ffmpeg) and run this again.")
        return 1
    if not FILMS.is_dir():
        print("demo-films/ isn't there yet. Run python3 tools/fetch_demo_films.py first.")
        return 1
    t0 = time.time()

    def film(name):
        p = FILMS / f"{name}.mov"
        info = json.loads((FILMS / f"{name}.info.json").read_text("utf-8")) if (FILMS / f"{name}.info.json").exists() else {}
        return (p if p.exists() else None), info

    EXC.mkdir(exist_ok=True)
    (EXC / "info.json").write_text(json.dumps({
        "title": "Excerpts", "tags": ["excerpts"],
        "notes": "Short excerpts from the Blender Foundation open movies. The credit for each film is on each video."},
        indent=2) + "\n", "utf-8")
    for name, start, length in EXCERPTS:
        src, info = film(name)
        if not src:
            log(f"skipped (no {name}.mov): excerpt at {mmss(start)}")
            continue
        dest = EXC / f"{name} excerpt at {start // 60}m{start % 60:02d}s.mp4"
        if force or not dest.exists():
            cut(ffmpeg, src, dest, start, length)
        dest.with_name(dest.stem + ".info.json").write_text(json.dumps({
            "title": f"{name}: excerpt at {mmss(start)}", "date": info.get("date", ""), "people": info.get("people", []),
            "tags": [name], "notes": info.get("notes", "")}, indent=2) + "\n", "utf-8")

    src, info = film(TWO_PARTS)
    if src:
        half = duration(ffprobe, src) / 2
        base = f"{TWO_PARTS} in two parts"
        p1, p2 = FILMS / f"{base} part 1.mp4", FILMS / f"{base} part 2.mp4"
        if force or not p1.exists():
            cut(ffmpeg, src, p1, 0, half)
        if force or not p2.exists():
            cut(ffmpeg, src, p2, half, None)
        (FILMS / f"{base}.info.json").write_text(json.dumps({
            "title": base, "date": info.get("date", ""), "people": info.get("people", []), "tags": [TWO_PARTS],
            "notes": info.get("notes", "") + " Cut in half for this demo, to show a video in two parts."}, indent=2) + "\n", "utf-8")

    if (FILMS / f"{CHAPTERS_FILM}.mov").exists():
        (FILMS / f"{CHAPTERS_FILM}.chapters.json").write_text(json.dumps(
            {"chapters": [{"time": t, "title": title} for t, title in CHAPTERS]}, indent=2) + "\n", "utf-8")
        log(f"wrote {CHAPTERS_FILM}.chapters.json ({len(CHAPTERS)} chapters)")
    log(f"done in {time.time() - t0:.0f}s. Point media_folder at demo-films and run Rebuild index.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
