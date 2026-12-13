#!/usr/bin/env python3
"""Real-browser playback check: drives headless Chrome through the DevTools protocol against a running copy of
Screening Room and checks that videos actually play.

    python3 tests/playback_check.py            (uses demo-films/ and sample-library/)

It starts its own copies of the site on test ports with temporary data folders (never config.json), checks:
playback starts and time advances, seeking to the middle (and that the server sent a range for it), progress is
saved and a reload resumes there, a "Skip to" chapter button, subtitles attached with cues, the move from part 1
to part 2 by itself, and the space and arrow keys. Then it stops every server and Chrome it started, by pid.
Results: tests/last_run_playback.txt and a dated copy in audits/.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True   # no __pycache__ in the repo folder
sys.path.insert(0, str(ROOT / "tests"))
from phone_shot import WS  # noqa: E402

PY = sys.executable
OUT = ROOT / "tests" / "last_run_playback.txt"
RESULTS, PROCS = [], []


def log(msg: str) -> None:
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)


def result(ok: bool, what: str) -> None:
    RESULTS.append(("PASS" if ok else "FAIL", what))
    log(("PASS  " if ok else "FAIL  ") + what)


def find_chrome() -> str:
    for c in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", shutil.which("google-chrome") or "",
              shutil.which("chromium") or ""):
        if c and os.path.exists(c):
            return c
    sys.exit("Chrome not found")


def start_site(media: Path, port: int, collections: Path | None = None):
    d = Path(tempfile.mkdtemp(prefix="sr-play-"))
    cfg = d / "config.json"
    cfg.write_text(json.dumps({"media_folder": str(media), "data_folder": str(d / "data"), "port": port, "max_streams": 6,
                               "collections_file": str(collections or d / "none.json")}))
    env = dict(os.environ, SR_CONFIG=str(cfg), PYTHONDONTWRITEBYTECODE="1")
    subprocess.run([PY, str(ROOT / "screening_room.py"), "index"], env=env, capture_output=True, timeout=600)
    p = subprocess.Popen([PY, str(ROOT / "screening_room.py"), "serve"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    PROCS.append(p)
    for _ in range(80):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/robots.txt", timeout=1)
            break
        except OSError:
            time.sleep(0.25)
    data = d / "data"
    cat = json.loads((data / "catalog.json").read_text())
    key = (data / "owner_key.txt").read_text().strip()
    log(f"site on port {port}: {len(cat['videos'])} videos from {media.name}/ (pid {p.pid})")
    return f"http://127.0.0.1:{port}", data, cat, key


def vid(cat, title):
    return next((v for v in cat["videos"] if v["title"] == title), None)


class Browser:
    def __init__(self, chrome: str):
        self.port = 9500 + os.getpid() % 400
        self.prof = tempfile.mkdtemp(prefix="sr-play-chrome-")
        self.p = subprocess.Popen([chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                                   f"--user-data-dir={self.prof}", f"--remote-debugging-port={self.port}", "--mute-audio",
                                   "--autoplay-policy=no-user-gesture-required", "--window-size=1280,900", "about:blank"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        PROCS.append(self.p)
        url = None
        for _ in range(80):
            try:
                tabs = json.load(urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=2))
                url = next(t["webSocketDebuggerUrl"] for t in tabs if t.get("type") == "page")
                break
            except (OSError, StopIteration, ValueError):
                time.sleep(0.25)
        if not url:
            sys.exit("Chrome's debugging port didn't answer")
        self.ws = WS(url)
        self.ws.call("Page.enable")
        log(f"Chrome started (pid {self.p.pid})")

    def go(self, url: str, wait: float = 3.0) -> None:
        self.ws.call("Page.navigate", url=url)
        time.sleep(wait)

    def js(self, expr: str, timeout: float = 30):
        r = self.ws.call("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True, timeout=int(timeout * 1000))
        if "exceptionDetails" in r:
            return {"error": str(r["exceptionDetails"].get("exception", {}).get("description", r["exceptionDetails"]))[:300]}
        return r.get("result", {}).get("value")

    def until(self, expr: str, timeout: float = 30) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if self.js(expr) is True:
                return True
            time.sleep(0.5)
        return False

    def key(self, key: str, code: str, keycode: int, text: str = "") -> None:
        for t in ("keyDown", "keyUp"):
            p = {"type": t, "key": key, "code": code, "windowsVirtualKeyCode": keycode}
            if text and t == "keyDown":
                p["text"] = text
            self.ws.call("Input.dispatchKeyEvent", **p)


def offset_range_served(data: Path, vid_id: str, part: int, after: float, min_start: int) -> bool:
    try:
        lines = (data / "logs" / "app.log").read_text().splitlines()
    except OSError:
        return False
    for line in lines:
        if "stream start" in line and f"id={vid_id} part={part} " in line:
            try:
                start = int(line.split("range=")[1].split("-")[0])
                t = datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S").timestamp()
            except (IndexError, ValueError):
                continue
            if start >= min_start and t >= after - 2:
                return True
    return False


def main() -> int:
    chrome = find_chrome()
    demo, sample = ROOT / "demo-films", ROOT / "sample-library"
    for p in (demo, sample):
        if not p.is_dir():
            sys.exit(f"{p.name}/ is missing")
    started = datetime.now()
    try:
        B, data, cat, key = start_site(demo, 5593, ROOT / "collections.demo.json")
        br = Browser(chrome)
        film = vid(cat, "Tears of Steel")
        chap = next((v for v in cat["videos"] if v["chapters"] and len(v["parts"]) == 1), None)
        two = next((v for v in cat["videos"] if len(v["parts"]) == 2), None)
        if not film:
            film = next(v for v in cat["videos"] if v["play"] == "direct")
        br.go(f"{B}/login?key={key}&next=/watch/{film['id']}", 4)
        V = "document.getElementById('vid')"

        # 1. starts and advances
        br.js(f"{V}.muted=true; {V}.play().then(()=>true).catch(e=>String(e))")
        ok = br.until(f"{V}.currentTime > 1", 30)
        t1 = br.js(f"{V}.currentTime") or 0
        time.sleep(3)
        t2 = br.js(f"{V}.currentTime") or 0
        result(ok and t2 > t1, f"playback starts and time advances ({film['title']}: {t1:.1f}s -> {t2:.1f}s)")

        # 2. seek to the middle
        dur = br.js(f"{V}.duration") or film["duration"]
        mid = dur / 2
        t_seek = time.time()
        br.js(f"{V}.currentTime={mid:.1f}")
        landed = br.until(f"Math.abs({V}.currentTime-{mid:.1f})<5 && !{V}.seeking && {V}.readyState>=3", 40)
        time.sleep(3)
        now = br.js(f"{V}.currentTime") or 0
        size = film["parts"][0]["size"]
        served = offset_range_served(data, film["id"], 1, t_seek, int(size * 0.2))
        result(landed and now >= mid - 1, f"seek to the middle lands there ({mid:.0f}s asked, at {now:.1f}s)")
        result(served, "the server answered a range request from inside the file for that seek (stream start log line, range starting past 20% of the file)")

        # 3. progress saved, reload resumes
        br.js(f"{V}.pause(); true")
        time.sleep(2)
        prog = json.loads((data / "progress.json").read_text()) if (data / "progress.json").exists() else {}
        saved = next((p for b in prog.values() for k, p in b.items() if k == film["id"]), None)
        result(bool(saved) and abs(saved["pos"] - now) < 6, f"progress saved on pause ({saved and saved['pos']}s, player at {now:.1f}s)")
        br.ws.call("Page.reload")
        time.sleep(4)
        resumed = br.until(f"{V}.readyState>=1 && {V}.currentTime>{(saved or {}).get('pos', 1) - 5:.1f}", 30)
        rt = br.js(f"{V}.currentTime") or 0
        txt = br.js("document.body.innerText.indexOf('Picking up where you left off')>=0")
        result(resumed and txt is True, f"after a reload the player resumes near that time (at {rt:.1f}s, resume line shown: {txt})")

        # 4. keyboard
        br.js(f"{V}.play().then(()=>true).catch(()=>false)")
        br.until(f"!{V}.paused && {V}.currentTime>{rt:.1f}", 20)
        br.js("document.activeElement && document.activeElement.blur && document.activeElement.blur(); true")
        br.key(" ", "Space", 32, " ")
        time.sleep(1)
        paused = br.js(f"{V}.paused")
        br.key(" ", "Space", 32, " ")
        time.sleep(1.5)
        playing = br.js(f"!{V}.paused")
        result(paused is True and playing is True, f"space pauses and plays again (paused: {paused}, playing again: {playing})")
        a = br.js(f"{V}.currentTime") or 0
        br.key("ArrowRight", "ArrowRight", 39)
        time.sleep(1.5)
        b = br.js(f"{V}.currentTime") or 0
        br.key("ArrowLeft", "ArrowLeft", 37)
        time.sleep(1.5)
        c = br.js(f"{V}.currentTime") or 0
        result(b - a >= 8, f"right arrow skips ahead 10 s ({a:.1f}s -> {b:.1f}s)")
        result(b - c >= 7, f"left arrow skips back 10 s ({b:.1f}s -> {c:.1f}s)")

        # 5. chapter button
        if chap:
            br.go(f"{B}/watch/{chap['id']}", 4)
            br.js(f"{V}.muted=true; {V}.play().then(()=>true).catch(()=>false)")
            br.until(f"{V}.currentTime>0.5", 20)
            c3 = chap["chapters"][min(2, len(chap["chapters"]) - 1)]
            n = br.js(f"(function(){{var b=document.querySelectorAll('.chapters button'); if(b.length<3&&b.length<1) return 0; "
                      f"b[{min(2, len(chap['chapters']) - 1)}].click(); return b.length;}})()")
            moved = br.until(f"Math.abs({V}.currentTime-{c3['t']})<4", 25)
            at = br.js(f"{V}.currentTime") or 0
            result(bool(n) and moved, f"'Skip to' button '{c3['title']}' moves to {c3['t']:.0f}s (at {at:.1f}s; {n} buttons on {chap['title']})")
        else:
            result(False, "no video with chapters.json in the demo library")

        # 6. two parts
        if two:
            br.go(f"{B}/watch/{two['id']}", 4)
            br.js(f"{V}.muted=true; {V}.play().then(()=>true).catch(()=>false)")
            br.until(f"{V}.readyState>=1 && {V}.duration>0", 30)
            br.js(f"{V}.currentTime={V}.duration-4; true")
            moved = br.until(f"{V}.src.slice(-2)==='/2' && !{V}.paused && {V}.currentTime>0.5", 60)
            cur = br.js("(function(){var b=document.querySelector('.parts button[aria-current=true]');return b?b.textContent:'';})()")
            result(moved and cur == "Part 2", f"part 1 ends and the player moves to part 2 by itself ({two['title']}; highlighted: {cur})")
        else:
            result(False, "no two-part video in the demo library")

        # 7. subtitles, on the sample library (no subtitle files may be downloaded)
        B2, data2, cat2, key2 = start_site(sample, 5594)
        sv = next((v for v in cat2["videos"] if any(v["subs"])), None)
        if sv:
            br.go(f"{B2}/login?key={key2}&next=/watch/{sv['id']}", 4)
            br.js(f"{V}.textTracks.length && ({V}.textTracks[0].mode='hidden'); true")
            ok = br.until(f"{V}.textTracks.length>0 && {V}.textTracks[0].cues && {V}.textTracks[0].cues.length>0", 20)
            info = br.js(f"[{V}.textTracks.length, {V}.textTracks[0] ? {V}.textTracks[0].label : '', "
                         f"{V}.textTracks[0] && {V}.textTracks[0].cues ? {V}.textTracks[0].cues.length : 0, "
                         f"{V}.textTracks[0] && {V}.textTracks[0].cues && {V}.textTracks[0].cues[0] ? {V}.textTracks[0].cues[0].text : '']")
            result(ok, f"subtitle track attached with cues ({sv['title']}: {info})")
        else:
            result(False, "no sample video with subtitles")
    finally:
        for p in PROCS:
            p.terminate()
        for p in PROCS:
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        log("stopped: " + ", ".join(f"pid {p.pid}" for p in PROCS))
    npass = sum(1 for r in RESULTS if r[0] == "PASS")
    text = (f"playback check {started:%Y-%m-%d %H:%M:%S} (headless Chrome through DevTools, muted)\n"
            + "".join(f"{s}  {w}\n" for s, w in RESULTS) + f"RESULT: {npass} passed, {len(RESULTS) - npass} failed\n")
    OUT.write_text(text)
    (ROOT / "audits").mkdir(exist_ok=True)
    (ROOT / "audits" / f"playback-{started:%Y-%m-%d-%H%M%S}.txt").write_text(text)
    print(text)
    return 0 if npass == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
