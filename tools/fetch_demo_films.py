#!/usr/bin/env python3
"""Download Blender Foundation open movies from download.blender.org into demo-films/, with credit files.

    python3 tools/fetch_demo_films.py          (download, or finish a download that stopped part way)
    python3 tools/fetch_demo_films.py --sizes  (only print the size of each file)

The addresses were checked against the directory listings on download.blender.org (December 2026). Each film is
an H.264 file with AAC audio in a MOV, which plays in every browser. Big Buck Bunny is only offered there inside a
zip, so the zip is downloaded and the .mov is taken out of it (the zip is then renamed to .zip.done; you can
delete it). Sintel is only offered as MKV (or a 4K MOV of several GB), which doesn't play in browsers, so it is
left out.

The films are licensed under Creative Commons Attribution. If you share them, keep the credit line with them: the
info.json written next to each file carries it, and the site shows it under Notes. demo-films/SOURCES.txt lists
each file with its address, size and licence.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "demo-films"
OUT = BASE / "Blender Open Movies"
HOST = "https://download.blender.org"
EXTRA_BIN = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"

# file name, path on download.blender.org, member inside the zip (or ""), year, licence, credit line, director, site
FILMS = [
    ("Big Buck Bunny.mov", "/peach/bigbuckbunny_movies/big_buck_bunny_720p_h264.mov.zip", "big_buck_bunny_720p_h264.mov",
     "2008", "CC BY 3.0", "Big Buck Bunny (c) copyright 2008, Blender Foundation / www.bigbuckbunny.org. "
     "Licensed under Creative Commons Attribution 3.0 (creativecommons.org/licenses/by/3.0/).",
     "Sacha Goedegebure", "peach.blender.org/the-team/"),
    ("Elephants Dream.mov", "/ED/elephantsdream-720-h264-st-aac.mov", "",
     "2006", "CC BY 2.5", "Elephants Dream (c) copyright 2006, Blender Foundation / Netherlands Media Art Institute / "
     "www.elephantsdream.org. Licensed under Creative Commons Attribution 2.5 (creativecommons.org/licenses/by/2.5/).",
     "Bassam Kurdali", "orange.blender.org/theteam/"),
    ("Tears of Steel.mov", "/demo/movies/ToS/tears_of_steel_720p.mov", "",
     "2012", "CC BY 3.0", "Tears of Steel (CC) Blender Foundation | mango.blender.org. "
     "Licensed under Creative Commons Attribution 3.0 (creativecommons.org/licenses/by/3.0/).",
     "Ian Hubert", "mango.blender.org/about/"),
]


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def head_size(url: str) -> int:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "screening-room-demo-fetch"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return int(r.headers.get("Content-Length") or 0)


def fetch(url: str, dest: Path, total: int) -> bool:
    """Download url to dest, resuming a .part file if one is there."""
    part = dest.with_name(dest.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    if total and have >= total:
        part.rename(dest)
        return True
    headers = {"User-Agent": "screening-room-demo-fetch"}
    if have:
        headers["Range"] = f"bytes={have}-"
        log(f"  resuming at {have >> 20} MB")
    t0, last, got = time.time(), time.time(), have
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            if have and r.status != 206:
                log("  the server ignored the resume request; starting over")
                have = got = 0
            with open(part, "ab" if have else "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if time.time() - last > 10:
                        rate = (got - have) / max(1, time.time() - t0) / 1e6
                        log(f"  {dest.name}: {got >> 20} of {total >> 20} MB ({rate:.1f} MB/s)")
                        last = time.time()
    except OSError as ex:
        log(f"  stopped: {ex}. Run this again to resume.")
        return False
    if total and part.stat().st_size != total:
        log(f"  size is {part.stat().st_size}, expected {total}. Run this again to resume.")
        return False
    part.rename(dest)
    log(f"  done in {time.time() - t0:.0f}s")
    return True


def probe(p: Path) -> str:
    ffprobe = shutil.which("ffprobe") or shutil.which("ffprobe", path=EXTRA_BIN)
    if not ffprobe:
        return "ffprobe not found"
    r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration:stream=codec_type,codec_name,width,height",
                        "-of", "json", str(p)], capture_output=True, text=True)
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return "ffprobe failed"
    s = d.get("streams") or []
    v = next((x for x in s if x.get("codec_type") == "video"), {})
    a = next((x for x in s if x.get("codec_type") == "audio"), {})
    dur = float((d.get("format") or {}).get("duration") or 0)
    return f"{v.get('codec_name')} {v.get('width')}x{v.get('height')}, {a.get('codec_name')} audio, {dur:.1f}s ({int(dur // 60)}m {int(dur % 60)}s)"


def main() -> int:
    sizes_only = "--sizes" in sys.argv
    OUT.mkdir(parents=True, exist_ok=True)
    plan = []
    for name, path, member, *_ in FILMS:
        size = head_size(HOST + path)
        plan.append((name, path, member, size))
        log(f"{name}: {HOST}{path} is {size / 1e6:.0f} MB")
    log(f"total {sum(p[3] for p in plan) / 1e6:.0f} MB")
    if sizes_only:
        return 0
    (OUT / "info.json").write_text(json.dumps({
        "title": "Blender Open Movies", "tags": ["animation", "open movies"],
        "notes": "Short films made by the Blender Foundation and released under Creative Commons Attribution licences."},
        indent=2) + "\n", "utf-8")
    sources = ["Blender Foundation open movies, downloaded from download.blender.org by tools/fetch_demo_films.py", ""]
    for (name, path, member, size), film in zip(plan, FILMS):
        _, _, _, year, lic, credit, director, site = film
        dest = OUT / name
        (OUT / f"{dest.stem}.info.json").write_text(json.dumps({
            "date": year, "people": [{"name": director, "role": "Director"}], "tags": [dest.stem, lic],
            "notes": credit}, indent=2) + "\n", "utf-8")
        if not dest.exists():
            log(f"downloading {name}")
            if member:
                z = BASE / Path(path).name
                if not z.exists() and not fetch(HOST + path, z, size):
                    continue
                log(f"  taking {member} out of {z.name}")
                tmp = dest.with_name(dest.name + ".tmp")
                with zipfile.ZipFile(z) as zf, zf.open(member) as src, open(tmp, "wb") as out:
                    shutil.copyfileobj(src, out, 1 << 20)
                tmp.rename(dest)
                z.rename(z.with_name(z.name + ".done"))
            elif not fetch(HOST + path, dest, size):
                continue
        else:
            log(f"already there: {name}")
        info = probe(dest)
        log(f"  {name}: {info}")
        sources += [name, f"  address: {HOST}{path}" + (f" (the .mov taken out of the zip: {member})" if member else ""),
                    f"  size: {dest.stat().st_size} bytes" + (f" (zip: {size} bytes)" if member else ""),
                    f"  video: {info}", f"  licence: {lic}", f"  credit: {credit}", f"  director: {director} (from {site})", ""]
    sources += ["Left out: Sintel. download.blender.org offers it only as MKV (durian/movies/Sintel.2010.720p.mkv.zip)",
                "or as a 4K MOV of several GB, and MKV doesn't play in browsers."]
    (BASE / "SOURCES.txt").write_text("\n".join(sources) + "\n", "utf-8")
    log("done. Next: python3 tools/make_demo_excerpts.py, then point media_folder at demo-films and run Rebuild index.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
