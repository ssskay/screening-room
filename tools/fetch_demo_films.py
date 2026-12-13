#!/usr/bin/env python3
"""Download a few Creative Commons open movies from the Blender Foundation into demo-films/, with credit files.

    python3 tools/fetch_demo_films.py

UNVERIFIED: the download addresses below were written from memory and have not been checked. Open each one in a
browser before running this, and fix any that moved. Each film is several hundred MB.

The films are licensed under Creative Commons Attribution (the version is listed per film). If you share them, keep
the credit line with them: the info.json written next to each file carries it, and the site shows it under Notes.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "demo-films" / "Blender Open Movies"

FILMS = [  # (file name, url (UNVERIFIED), year, licence, credit)
    ("Big Buck Bunny.mp4",
     "https://download.blender.org/peach/bigbuckbunny_movies/BigBuckBunny_320x180.mp4",
     "2008", "CC BY 3.0", "Big Buck Bunny (c) 2008 Blender Foundation, www.bigbuckbunny.org. Licensed under CC BY 3.0."),
    ("Sintel.mp4",
     "https://download.blender.org/durian/movies/Sintel.2010.720p.mp4",
     "2010", "CC BY 3.0", "Sintel (c) 2010 Blender Foundation, www.sintel.org. Licensed under CC BY 3.0."),
    ("Tears of Steel.mov",
     "https://download.blender.org/mango/download.blender.org/demo/movies/ToS/tears_of_steel_720p.mov",
     "2012", "CC BY 3.0", "Tears of Steel (c) 2012 Blender Foundation, mango.blender.org. Licensed under CC BY 3.0."),
    ("Elephants Dream.mov",
     "https://download.blender.org/ED/elephantsdream-720-h264-st-aac.mov",
     "2006", "CC BY 2.5", "Elephants Dream (c) 2006 Blender Foundation, orange.blender.org. Licensed under CC BY 2.5."),
]


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def fetch(url: str, dest: Path) -> bool:
    tmp = dest.with_name(dest.name + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "screening-room-demo-fetch"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            got, last = 0, time.time()
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if time.time() - last > 5:
                    log(f"  {dest.name}: {got >> 20} MB" + (f" of {total >> 20} MB" if total else ""))
                    last = time.time()
    except OSError as ex:
        log(f"  failed: {url} ({ex})")
        tmp.unlink(missing_ok=True)
        return False
    tmp.rename(dest)
    return True


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "info.json").write_text(json.dumps({
        "title": "Blender Open Movies", "tags": ["animation", "open movies"],
        "notes": "Short films made by the Blender Foundation and released under Creative Commons Attribution licences."},
        indent=2) + "\n", "utf-8")
    credits = []
    for name, url, year, lic, credit in FILMS:
        dest = OUT / name
        stem = dest.stem
        (OUT / f"{stem}.info.json").write_text(json.dumps({"date": year, "notes": credit, "tags": [lic]}, indent=2) + "\n", "utf-8")
        credits.append(credit)
        if dest.exists():
            log(f"already there: {name}")
            continue
        log(f"downloading {name}")
        fetch(url, dest)
    (OUT / "CREDITS.txt").write_text("\n".join(credits) + "\n", "utf-8")
    log(f"done. Point media_folder at {OUT.parent} (or move the folder into your media folder) and run Rebuild index.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
