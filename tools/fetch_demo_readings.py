#!/usr/bin/env python3
"""Download fifteen public-domain readings of one short speech into demo-readings/, to try tools/captions.py on.

    python3 tools/fetch_demo_readings.py          (download, or finish a download that stopped part way)
    python3 tools/fetch_demo_readings.py --sizes  (only print the size of each file)

The speech is Abraham Lincoln's Gettysburg Address (1863). The recordings are fifteen readings by LibriVox
volunteers, published together for the speech's 150th anniversary in 2013: about 36 minutes and 17 MB in all, from
one archive.org item. File names and sizes are read from archive.org's own file list when this runs.

LibriVox recordings are in the public domain; archive.org marks this item with the Public Domain Mark. The speech
itself is long out of copyright; its text (the final version Lincoln wrote out, known as the Bliss copy) is in this
file and is written to demo-readings/_script/. This script writes the licence line archive.org reports today into
demo-readings/SOURCES.txt.

The readings are sound only, so each one is made into a video with a title card (ffmpeg is needed for that).
Nothing downloaded here goes into the repository: demo-readings/ is in .gitignore.

Why fifteen readings of the same words: it is the case tools/captions.py was written for. Caption one reading from the
text, then let the other fourteen borrow that caption file. Next steps are printed at the end.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from make_sample_library import text_png  # noqa: E402  (the small built-in pixel font, so ffmpeg needs no text filter)

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "demo-readings"
SERIES = BASE / "The Gettysburg Address"
DOWN = BASE / "_downloads"
SCRIPT = BASE / "_script" / "gettysburg-address.txt"
ITEM = "gettysburgaddress_150anniv_1311_librivox"
PAGE = "https://archive.org/details/" + ITEM
EXTRA_BIN = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
UA = {"User-Agent": "screening-room-demo-fetch"}
COLOURS = [(38, 58, 92, 255), (86, 44, 58, 255), (40, 78, 62, 255), (84, 62, 30, 255), (58, 44, 88, 255)]

TEXT = """Four score and seven years ago our fathers brought forth on this continent, a new nation, conceived in Liberty, and dedicated to the proposition that all men are created equal.

Now we are engaged in a great civil war, testing whether that nation, or any nation so conceived and so dedicated, can long endure. We are met on a great battle-field of that war. We have come to dedicate a portion of that field, as a final resting place for those who here gave their lives that that nation might live. It is altogether fitting and proper that we should do this.

But, in a larger sense, we can not dedicate \u2014 we can not consecrate \u2014 we can not hallow \u2014 this ground. The brave men, living and dead, who struggled here, have consecrated it, far above our poor power to add or detract. The world will little note, nor long remember what we say here, but it can never forget what they did here. It is for us the living, rather, to be dedicated here to the unfinished work which they who fought here have thus far so nobly advanced. It is rather for us to be here dedicated to the great task remaining before us \u2014 that from these honored dead we take increased devotion to that cause for which they gave the last full measure of devotion \u2014 that we here highly resolve that these dead shall not have died in vain \u2014 that this nation, under God, shall have a new birth of freedom \u2014 and that government of the people, by the people, for the people, shall not perish from the earth.
"""


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def fetch(url: str, dest: Path, total: int) -> bool:
    """Download url to dest through a .part file; a file of the wrong size is not kept."""
    part = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r, open(part, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    except OSError as ex:
        log(f"  stopped: {ex}. Run this again.")
        return False
    if total and part.stat().st_size != total:
        log(f"  size is {part.stat().st_size}, expected {total}. Run this again.")
        return False
    part.rename(dest)
    return True


def main() -> int:
    sizes_only = "--sizes" in sys.argv
    ffmpeg = shutil.which("ffmpeg") or shutil.which("ffmpeg", path=EXTRA_BIN)
    if not ffmpeg and not sizes_only:
        print("ffmpeg isn't installed. Install it (for example with Homebrew: brew install ffmpeg) and run this again.")
        return 1
    with urllib.request.urlopen(urllib.request.Request(f"https://archive.org/metadata/{ITEM}", headers=UA), timeout=60) as r:
        meta = json.loads(r.read().decode("utf-8"))
    lic = (meta.get("metadata") or {}).get("licenseurl") or "none given on archive.org (LibriVox: public domain in the USA)"
    files = sorted((f for f in meta.get("files", []) if f["name"].endswith("_64kb.mp3")), key=lambda f: f["name"])
    if not files:
        log(f"No readings found in {PAGE}. The item may have changed; nothing was downloaded.")
        return 1
    total = sum(int(f.get("size") or 0) for f in files)
    for f in files:
        log(f"{f['name']}: {int(f.get('size') or 0) / 1e6:.1f} MB, {f.get('length')}")
    log(f"{len(files)} readings, {total / 1e6:.0f} MB in all")
    if sizes_only:
        return 0
    for d in (SERIES, DOWN, SCRIPT.parent):
        d.mkdir(parents=True, exist_ok=True)
    SCRIPT.write_text(TEXT, "utf-8")
    (SERIES / "info.json").write_text(json.dumps({
        "title": "The Gettysburg Address", "tags": ["speech", "reading", "public domain"],
        "notes": "Abraham Lincoln's speech of 1863, read by fifteen LibriVox volunteers for its 150th anniversary. "
                 "The recordings are in the public domain. Captions made with tools/captions.py."}, indent=2) + "\n", "utf-8")
    sources = ["Readings of the Gettysburg Address (Abraham Lincoln, 1863), downloaded by tools/fetch_demo_readings.py", "",
               f"archive.org item: {PAGE}", f"licence as archive.org reports it: {lic}",
               "text: the Bliss copy of the speech, included in tools/fetch_demo_readings.py (public domain)", ""]
    made = 0
    for n, f in enumerate(files, 1):
        name, size = f["name"], int(f.get("size") or 0)
        reader = name.split("_")[-2].upper()
        mp3 = DOWN / name
        if not mp3.exists():
            log(f"downloading reading {n} of {len(files)} ({reader})")
            if not fetch(f"https://archive.org/download/{ITEM}/{name}", mp3, size):
                return 1
        target = SERIES / f"Read by {reader}.mp4"
        (SERIES / f"{target.stem}.info.json").write_text(json.dumps({
            "title": f"The Gettysburg Address, read by {reader}", "date": "2013",
            "people": [{"name": f"{reader} (LibriVox volunteer)", "role": "Reader"}], "tags": ["LibriVox", "public domain"],
            "notes": f"One of fifteen readings LibriVox published for the speech's 150th anniversary. Public domain recording. {PAGE}"},
            indent=2) + "\n", "utf-8")
        sources.append(f"{target.name}: https://archive.org/download/{ITEM}/{name} ({size} bytes)")
        if target.exists():
            continue
        card = DOWN / f"{target.stem}.png"
        text_png(card, 1280, 720, ["The Gettysburg Address", f"Read by {reader}", "LibriVox, 2013", "Public domain"],
                 band=(0, 0, 0, 0), fill=COLOURS[(n - 1) % len(COLOURS)])
        tmp = target.with_name(target.stem + ".tmp.mp4")
        cmd = [ffmpeg, "-nostdin", "-y", "-v", "error", "-loop", "1", "-framerate", "2", "-i", str(card), "-i", str(mp3),
               "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "30", "-pix_fmt", "yuv420p", "-g", "20",
               "-c:a", "aac", "-b:a", "64k", "-ac", "1", "-shortest", "-movflags", "+faststart", str(tmp)]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            log(f"FAILED {target.name}: {r.stderr.strip()[:400]}")
            return 1
        tmp.rename(target)
        made += 1
    (BASE / "SOURCES.txt").write_text("\n".join(sources) + "\n", "utf-8")
    first = sorted(SERIES.glob("Read by *.mp4"))[0].name
    log(f"done: {made} videos made. Next:")
    log('  python3 tools/captions.py listen "demo-readings/The Gettysburg Address/"*.mp4')
    log(f'  python3 tools/captions.py script "demo-readings/The Gettysburg Address/{first}" --script demo-readings/_script/gettysburg-address.txt')
    log(f'  python3 tools/captions.py borrow "demo-readings/The Gettysburg Address/Read by DJ.mp4" '
        f'--from "demo-readings/The Gettysburg Address/{Path(first).stem}.en.vtt"')
    log("  then point media_folder in config.json at demo-readings and run Rebuild index.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
