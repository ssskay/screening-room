#!/usr/bin/env python3
"""Screening Room: a private, password-protected site for sharing your own videos with friends.

Single file, Python 3.10+ standard library only. ffmpeg and ffprobe are optional: with them the site shows stills,
running times and resolutions; without them it still lists and plays your files.

    python3 screening_room.py                 start the site (same as `serve`)
    python3 screening_room.py index           rebuild catalog.json from the media folder
    python3 screening_room.py index --stills  rebuild it and make stills with ffmpeg
    python3 screening_room.py owner-link      print the owner login link
    python3 screening_room.py selfcheck       run the built-in checks (no server needed)

Settings live in config.json (made on first run; see the README). Logs go to logs/.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import html
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
from datetime import datetime
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP = Path(__file__).resolve().parent
DEFAULTS = {
    "site_title": "Screening Room",
    "media_folder": "media",
    "data_folder": ".",
    "collections_file": "collections.json",
    "host": "127.0.0.1",
    "port": 5570,
    "max_streams": 6,
    "owner_name": "Owner",
    "cookie_secure": False,
    "ffmpeg": "ffmpeg",
    "ffprobe": "ffprobe",
}
EXTRA_BIN = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
VIDEO_EXT = {".mp4", ".m4v", ".mov", ".mkv", ".webm", ".avi", ".wmv", ".flv", ".mpg", ".mpeg", ".ts", ".mts",
             ".m2ts", ".vob", ".3gp", ".ogv"}
IMG_EXT = (".jpg", ".jpeg", ".png", ".webp")
SUB_EXT = (".srt", ".vtt")
VIDEO_TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4", ".webm": "video/webm"}
IMG_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
LANGS = {"en": "English", "eng": "English", "es": "Spanish", "fr": "French", "de": "German", "it": "Italian",
         "pt": "Portuguese", "ja": "Japanese", "ko": "Korean", "zh": "Chinese", "nl": "Dutch", "sv": "Swedish"}
REQUEST_MAX_CHARS = 300
REQUESTS_PER_DAY = 10
SHELF_MAX = 20
LOGIN_MAX, LOGIN_WINDOW = 10, 15 * 60


class Settings:
    pass


S = Settings()
log = logging.getLogger("screening_room")


def find_bin(name: str) -> str:
    return shutil.which(name) or shutil.which(name, path=EXTRA_BIN) or ""


def load_config(create: bool = True) -> None:
    cfg_path = Path(os.environ.get("SR_CONFIG") or (APP / "config.json")).expanduser().resolve()
    cfg = dict(DEFAULTS)
    if cfg_path.exists():
        try:
            user = json.loads(cfg_path.read_text("utf-8"))
        except ValueError as ex:
            sys.exit(f"{cfg_path.name} is not valid JSON: {ex}")
        cfg.update({k: v for k, v in user.items() if k in DEFAULTS})
    elif create:
        cfg_path.write_text(json.dumps(DEFAULTS, indent=2) + "\n", "utf-8")
        print(f"Made {cfg_path} with the default settings.")
    base = cfg_path.parent

    def rel(p) -> Path:
        q = Path(os.path.expanduser(str(p)))
        return (q if q.is_absolute() else base / q).resolve()

    S.config_path = cfg_path
    S.title = str(cfg["site_title"]).strip() or "Screening Room"
    S.media = rel(os.environ.get("SR_MEDIA") or cfg["media_folder"])
    S.data = rel(os.environ.get("SR_DATA_DIR") or cfg["data_folder"])
    S.collections_file = rel(cfg["collections_file"])
    S.host = os.environ.get("SR_HOST") or str(cfg["host"])
    S.port = int(os.environ.get("SR_PORT") or cfg["port"])
    S.max_streams = max(1, int(os.environ.get("SR_MAX_STREAMS") or cfg["max_streams"]))
    S.owner_name = str(cfg["owner_name"]).strip()[:40] or "Owner"
    S.cookie_secure = bool(cfg["cookie_secure"])
    S.ffmpeg = find_bin(str(cfg["ffmpeg"]))
    S.ffprobe = find_bin(str(cfg["ffprobe"]))
    S.data.mkdir(parents=True, exist_ok=True)
    S.logs = S.data / "logs"
    S.logs.mkdir(exist_ok=True)
    S.catalog = S.data / "catalog.json"
    S.probe_cache = S.data / "probe_cache.json"
    S.stills = S.data / "stills"
    S.pw_file = S.data / "friend_password.txt"
    S.key_file = S.data / "owner_key.txt"
    S.secret_file = S.data / "cookie_secret.txt"
    S.requests = S.data / "requests.jsonl"
    S.picks = S.data / "picks.json"
    S.progress = S.data / "progress.json"
    if not log.handlers:
        log.setLevel(logging.INFO)
        h = logging.FileHandler(S.logs / "app.log", encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)


# ---------------------------------------------------------------- small helpers
def e(s) -> str:
    return html.escape(str(s if s is not None else ""), quote=True)


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 or word.endswith('series') else 's'}"


def js_json(o) -> str:
    return (json.dumps(o, ensure_ascii=False, separators=(",", ":"))
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def slugify(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-zA-Z0-9]+", "-", s).strip("-").lower()[:80] or "x"


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", s))


def nat_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text("utf-8"))
    except FileNotFoundError:
        return default
    except (ValueError, OSError) as ex:
        log.warning("could not read %s: %s", p.name, ex)
        return default


def write_json(p: Path, obj, mode=0o600) -> None:
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), "utf-8")
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, p)


def fmt_runtime(seconds) -> str:
    """2h 12m, 2h on the hour, 47m under an hour, 35s under a minute. Never 2:12."""
    s = int(round(float(seconds or 0)))
    if s <= 0:
        return ""
    if s < 60:
        return f"{s}s"
    m = (s + 30) // 60
    h, m = divmod(m, 60)
    if h and m:
        return f"{h}h {m}m"
    return f"{h}h" if h else f"{m}m"


def res_label(w, h) -> str:
    """Resolution badge from the shorter side, so vertical videos are labelled the same way."""
    w, h = int(w or 0), int(h or 0)
    side = min(w, h) if w and h else h
    if w and h:   # a letterboxed 1280x534 film is 720p: go by the long side when the picture is wider than 16:9
        side = max(side, round(max(w, h) * 9 / 16))
    if not side:
        return ""
    for floor, lab in ((2000, "4K"), (1400, "1440p"), (1000, "1080p"), (700, "720p"), (540, "576p"), (440, "480p")):
        if side >= floor:
            return lab
    return f"{side}p"


def tint(name: str) -> str:
    """A muted dark colour that stays the same for a given title."""
    h = int(hashlib.md5(str(name).encode("utf-8")).hexdigest()[:6], 16)
    return f"hsl({h % 360} 28% {24 + (h >> 9) % 6}%)"


def fmt_date(d: str) -> str:
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", d or "")
    if m:
        try:
            dt = datetime(int(m[1]), int(m[2]), int(m[3]))
            return f"{dt.day} {dt.strftime('%B %Y')}"
        except ValueError:
            return d
    m = re.fullmatch(r"(\d{4})-(\d{2})", d or "")
    if m:
        try:
            return datetime(int(m[1]), int(m[2]), 1).strftime("%B %Y")
        except ValueError:
            return d
    return d or ""


def chap_when(c, nparts) -> str:
    return (f"part {c['part']}, " if nparts > 1 else "") + clock(c["t"])


def clock(sec: float) -> str:
    sec = int(sec)
    h, r = divmod(sec, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_time(t) -> float:
    if isinstance(t, (int, float)):
        return float(t)
    m = re.fullmatch(r"\s*(?:(\d+):)?(\d{1,2}):(\d{2})(?:\.(\d+))?\s*", str(t or ""))
    if m:
        return int(m[1] or 0) * 3600 + int(m[2]) * 60 + int(m[3]) + float("0." + (m[4] or "0"))
    try:
        return float(t)
    except (TypeError, ValueError):
        return -1.0


def inside(root: Path, rel: str):
    """The real path of root/rel, or None if it would land outside root (path safety for every served file)."""
    if not rel or "\x00" in rel:
        return None
    try:
        root_r = root.resolve()
        p = (root_r / rel).resolve()
        p.relative_to(root_r)
    except (ValueError, OSError, RuntimeError):
        return None
    return p


# ---------------------------------------------------------------- index: scan the media folder
PART_RE = re.compile(r"^(?P<base>.*?)[\s._-]*(?:part|pt)[\s._-]*(?P<n>\d{1,2})$", re.I)
DATE_RE = re.compile(r"^(\d{4})[-_.](\d{2})(?:[-_.](\d{2}))?[\s._-]+(.+)$")


def split_part(stem: str):
    m = PART_RE.match(stem)
    if m and m.group("base").strip(" ._-"):
        return m.group("base").strip(" ._-"), int(m.group("n"))
    return stem, 0


def clean_title(base: str):
    t = base.replace("_", " ")
    if " " not in t:
        t = t.replace(".", " ")
    t = re.sub(r"\s+", " ", t).strip(" .-")
    d = ""
    m = DATE_RE.match(t)
    if m:
        d = "-".join(x for x in m.group(1, 2, 3) if x)
        t = m.group(4).strip(" .-")
    return (t or base), d


def probe_file(path: Path, rel: str, st, cache: dict, new_cache: dict):
    key = f"{rel}|{st.st_size}|{int(st.st_mtime)}"
    if key in cache:
        new_cache[key] = cache[key]
        return cache[key], False
    if not S.ffprobe:
        return None, False
    try:
        out = subprocess.run([S.ffprobe, "-v", "error", "-show_entries",
                              "format=duration:stream=codec_type,codec_name,width,height", "-of", "json", str(path)],
                             capture_output=True, text=True, timeout=120)
        d = json.loads(out.stdout or "{}")
    except (subprocess.SubprocessError, ValueError, OSError) as ex:
        log.warning("ffprobe failed on %s: %s", rel, ex)
        return None, False
    streams = d.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video" and s.get("codec_name") not in ("mjpeg", "png")), {})
    a = next((s for s in streams if s.get("codec_type") == "audio"), {})
    try:
        dur = float((d.get("format") or {}).get("duration") or 0)
    except ValueError:
        dur = 0.0
    info = {"duration": round(dur, 2), "width": int(v.get("width") or 0), "height": int(v.get("height") or 0),
            "vcodec": v.get("codec_name", ""), "acodec": a.get("codec_name", "")}
    new_cache[key] = info
    return info, True


def play_mode(ext: str, p):
    """('direct'|'ask'|'no', mime to ask the browser about). H.264 + AAC/MP3 in MP4 always plays; HEVC, AV1 and
    WebM are asked of each browser; everything else doesn't play in browsers."""
    if not p:
        return ("direct", "") if ext in (".mp4", ".m4v", ".mov") else (("ask", "video/webm") if ext == ".webm" else ("no", ""))
    v, a = p.get("vcodec", ""), p.get("acodec", "")
    if ext in (".mp4", ".m4v", ".mov"):
        if a not in ("", "aac", "mp3"):
            return "no", ""
        if v == "h264":
            return "direct", ""
        if v == "hevc":
            return "ask", 'video/mp4; codecs="hvc1.1.6.L93.B0"'
        if v == "av1":
            return "ask", 'video/mp4; codecs="av01.0.08M.08"'
        return "no", ""
    if ext == ".webm" and v in ("vp8", "vp9", "av1") and a in ("", "opus", "vorbis"):
        vc = {"vp8": "vp8", "vp9": "vp9", "av1": "av01.0.08M.08"}[v]
        return "ask", f'video/webm; codecs="{vc}' + (f',{a}"' if a else '"')
    return "no", ""


def find_subs(listing, stem: str, base: str, single: bool, d_rel: str):
    out = []
    for name in listing:
        low = name.lower()
        ext = os.path.splitext(low)[1]
        if ext not in SUB_EXT:
            continue
        for s in ([stem] + ([base] if single and base != stem else [])):
            sl = s.lower()
            if low == sl + ext or low.startswith(sl + "."):
                mid = name[len(s):-len(ext)].strip(".")
                if "." in mid:   # "Talk part 1.en.srt" matched as base: skip, it belongs to a part
                    break
                label = LANGS.get(mid.lower(), mid) if mid else "Subtitles"
                out.append({"rel": (d_rel + "/" if d_rel else "") + name, "label": label or "Subtitles",
                            "lang": mid.lower()[:8] if mid.lower() in LANGS else ""})
                break
    out.sort(key=lambda x: (x["label"] != "English", x["label"]))
    return out


def parse_people(raw):
    out = []
    for p in raw or []:
        if isinstance(p, str) and p.strip():
            out.append({"name": p.strip()[:80], "role": ""})
        elif isinstance(p, dict) and str(p.get("name", "")).strip():
            out.append({"name": str(p["name"]).strip()[:80], "role": str(p.get("role", "") or "").strip()[:60]})
    return out


def parse_tags(raw):
    if isinstance(raw, str):
        raw = [x for x in raw.split(",")]
    return [str(t).strip()[:40] for t in (raw or []) if str(t).strip()]


def parse_chapters(raw):
    if isinstance(raw, dict):
        raw = raw.get("chapters")
    out = []
    for c in raw or []:
        if not isinstance(c, dict):
            continue
        t = parse_time(c.get("time", c.get("start")))
        title = str(c.get("title", "")).strip()[:100]
        if t < 0 or not title:
            continue
        try:
            part = max(1, int(c.get("part", 1)))
        except (TypeError, ValueError):
            part = 1
        out.append({"t": round(t, 2), "title": title, "part": part})
    out.sort(key=lambda c: (c["part"], c["t"]))
    return out


def find_image(listing, names, d_rel: str) -> str:
    low = {n.lower(): n for n in listing}
    for nm in names:
        for ext in IMG_EXT:
            if (nm + ext).lower() in low:
                return (d_rel + "/" if d_rel else "") + low[(nm + ext).lower()]
    return ""


def build_index(stills: bool = False) -> dict:
    t0 = time.time()
    media = S.media
    cat = {"built": datetime.now().isoformat(timespec="seconds"), "ffprobe": bool(S.ffprobe), "series": [], "videos": []}
    if not media.is_dir():
        log.warning("index: media folder not found: %s", media)
        print(f"The media folder doesn't exist yet: {media}")
        write_json(S.catalog, cat)
        return cat
    media_r = media.resolve()
    cache = read_json(S.probe_cache, {}) or {}
    new_cache, probed = {}, 0
    groups, listings, skipped = {}, {}, 0
    for root, dirs, files in os.walk(media, followlinks=True):
        dirs[:] = sorted((d for d in dirs if not d.startswith((".", "_"))), key=nat_key)
        rroot = Path(root)
        d_rel = rroot.relative_to(media).as_posix()
        d_rel = "" if d_rel == "." else d_rel
        listings[d_rel] = files
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if f.startswith(".") or ext not in VIDEO_EXT:
                continue
            rel = (d_rel + "/" if d_rel else "") + f
            if not inside(media_r, rel):
                skipped += 1
                log.warning("index: skipped %s (it points outside the media folder)", rel)
                continue
            stem = os.path.splitext(f)[0]
            base, n = split_part(stem)
            g = groups.setdefault((d_rel, base.lower()), {"base": base, "dir": d_rel, "files": []})
            g["files"].append({"n": n, "name": f, "stem": stem, "rel": rel, "ext": ext})

    series_info = {}
    for top in sorted({g["dir"].split("/")[0] for g in groups.values() if g["dir"]}, key=nat_key):
        info = read_json(media / top / "info.json", {}) or {}
        title = str(info.get("title") or clean_title(top)[0]).strip()[:120]
        series_info[top] = {"info": info, "title": title,
                            "poster": (top + "/" + info["poster"]) if info.get("poster") and inside(media_r, top + "/" + str(info["poster"]))
                            else find_image(listings.get(top, []), ["poster", "cover", "folder"], top)}
    slugs = {}
    for top in series_info:
        s = slugify(series_info[top]["title"])
        k, i = s, 2
        while k in slugs.values():
            k, i = f"{s}-{i}", i + 1
        slugs[top] = k

    videos = []
    for (d_rel, _), g in groups.items():
        files = sorted(g["files"], key=lambda x: (x["n"], nat_key(x["name"])))
        first = files[0]
        d = media / d_rel if d_rel else media
        listing = listings.get(d_rel, [])
        top = d_rel.split("/")[0] if d_rel else None
        sinfo = series_info.get(top, {}).get("info", {}) if top else {}
        side = {}
        for nm in dict.fromkeys([first["stem"], g["base"]]):
            side = read_json(d / f"{nm}.info.json", None)
            if isinstance(side, dict):
                break
            side = {}
        title, fdate = clean_title(g["base"])
        title = str(side.get("title") or title).strip()[:160]
        parts, subs = [], []
        single = len(files) == 1
        for f in files:
            p = media / f["rel"]
            try:
                st = p.stat()
            except OSError:
                continue
            info, was_new = probe_file(p, f["rel"], st, cache, new_cache)
            probed += was_new
            mode, mime = play_mode(f["ext"], info)
            parts.append({"rel": f["rel"], "size": st.st_size, "mtime": int(st.st_mtime),
                          "duration": (info or {}).get("duration", 0), "width": (info or {}).get("width", 0),
                          "height": (info or {}).get("height", 0), "vcodec": (info or {}).get("vcodec", ""),
                          "acodec": (info or {}).get("acodec", ""), "play": mode, "mime": mime})
            subs.append(find_subs(listing, f["stem"], g["base"], single, d_rel))
        if not parts:
            continue
        chapters = []
        for nm in dict.fromkeys([first["stem"], g["base"]]):
            raw = read_json(d / f"{nm}.chapters.json", None)
            if raw is not None:
                chapters = parse_chapters(raw)
                break
        poster = ""
        if side.get("poster") and inside(media_r, (d_rel + "/" if d_rel else "") + str(side["poster"])):
            poster = (d_rel + "/" if d_rel else "") + str(side["poster"])
        if not poster:
            poster = find_image(listing, list(dict.fromkeys([first["stem"], g["base"]])), d_rel)
        people = parse_people(side.get("people"))
        for p in parse_people(sinfo.get("people")):
            if all(norm(p["name"]) != norm(q["name"]) for q in people):
                people.append(p)
        tags = list(dict.fromkeys(parse_tags(sinfo.get("tags")) + parse_tags(side.get("tags"))))
        modes = [p["play"] for p in parts]
        play = "no" if "no" in modes else ("ask" if "ask" in modes else "direct")
        mime = next((p["mime"] for p in parts if p["play"] == "ask"), "")
        date = str(side.get("date") or fdate or "").strip()[:10]
        vid = hashlib.sha1(f"{d_rel}/{g['base'].lower()}".encode("utf-8")).hexdigest()[:10]
        biggest = max(parts, key=lambda p: (p["height"], p["width"]))
        videos.append({
            "id": vid, "title": title, "series": slugs.get(top) if top else None, "date": date,
            "year": date[:4] if date[:4].isdigit() else "", "place": str(side.get("place") or sinfo.get("place") or "")[:120],
            "people": people, "tags": tags, "notes": str(side.get("notes") or "")[:4000], "poster": poster,
            "parts": parts, "subs": subs, "chapters": chapters, "play": play, "mime": mime,
            "duration": round(sum(p["duration"] for p in parts), 2), "width": biggest["width"], "height": biggest["height"],
            "added": max(p["mtime"] for p in parts), "order": nat_key(first["name"])})
    videos.sort(key=lambda v: (v["series"] or "~", v["date"] or "9999", v["order"]))
    for v in videos:
        v.pop("order")
    for top, si in series_info.items():
        vids = [v["id"] for v in videos if v["series"] == slugs[top]]
        if vids:
            cat["series"].append({"slug": slugs[top], "title": si["title"], "notes": str(si["info"].get("notes") or "")[:4000],
                                  "poster": si["poster"], "videos": vids})
    cat["series"].sort(key=lambda s: nat_key(s["title"]))
    cat["videos"] = videos
    write_json(S.catalog, cat)
    write_json(S.probe_cache, new_cache)
    standalone = sum(1 for v in videos if not v["series"])
    msg = (f"index: {plural(len(videos), 'video')} in {plural(len(cat['series']), 'series')} ({standalone} standalone), "
           f"{probed} probed, {len(new_cache) - probed} from cache, ffprobe {'found' if S.ffprobe else 'not found'}, "
           f"{skipped} skipped, {time.time() - t0:.1f}s")
    log.info(msg)
    print(msg)
    if stills:
        make_stills(cat)
    return cat


def make_stills(cat: dict, force: bool = False) -> None:
    """Up to 4 stills per video (1280 px wide at most) and thumbnails (480 px) in stills/<id>/."""
    if not S.ffmpeg:
        print("ffmpeg not found, so no stills were made. The site uses title cards instead.")
        log.info("stills: ffmpeg not found")
        return
    t0, made, kept = time.time(), 0, 0
    S.stills.mkdir(exist_ok=True)
    media_r = S.media.resolve()
    for v in cat["videos"]:
        out = S.stills / v["id"]
        stamp = [[p["rel"], p["size"], p["mtime"]] for p in v["parts"]]
        old = read_json(out / "stamp.json", {}) or {}
        if not force and old.get("src") == stamp and (out / "t1.jpg").exists():
            kept += 1
            continue
        out.mkdir(parents=True, exist_ok=True)
        total = sum(p["duration"] for p in v["parts"])
        spots = []
        if total > 0:
            for frac in (0.12, 0.35, 0.6, 0.85):
                at, k = frac * total, 0
                while k < len(v["parts"]) - 1 and at > v["parts"][k]["duration"]:
                    at -= v["parts"][k]["duration"]
                    k += 1
                spots.append((k, max(0.0, at)))
        else:
            spots = [(0, 1.0)]
        n = 0
        for k, at in spots:
            src = inside(media_r, v["parts"][k]["rel"])
            if not src:
                continue
            big, thumb = out / f"{n + 1}.jpg", out / f"t{n + 1}.jpg"
            try:
                r = subprocess.run([S.ffmpeg, "-nostdin", "-v", "error", "-ss", f"{at:.2f}", "-i", str(src), "-frames:v", "1",
                                    "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", "-y", str(big)],
                                   capture_output=True, text=True, timeout=180)
                if r.returncode != 0 or not big.exists() or big.stat().st_size == 0:
                    log.warning("stills: no frame at %.1fs in %s: %s", at, v["parts"][k]["rel"], (r.stderr or "").strip()[:200])
                    continue
                subprocess.run([S.ffmpeg, "-nostdin", "-v", "error", "-i", str(big), "-vf", "scale=480:-2", "-q:v", "4", "-y",
                                str(thumb)], capture_output=True, timeout=60)
                n += 1
            except (subprocess.SubprocessError, OSError) as ex:
                log.warning("stills: ffmpeg failed on %s: %s", v["parts"][k]["rel"], ex)
        write_json(out / "stamp.json", {"src": stamp, "n": n})
        made += 1
        print(f"  stills: {v['title']} ({n})")
    msg = f"stills: made for {made} videos, {kept} already up to date, {time.time() - t0:.1f}s"
    log.info(msg)
    print(msg)


# ---------------------------------------------------------------- secrets and login
def _make_secret_file(p: Path, value: str) -> None:
    p.write_text(value + "\n", encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def friend_pw() -> str:
    if not S.pw_file.exists():
        _make_secret_file(S.pw_file, secrets.token_urlsafe(12))
        log.info("made a new friend_password.txt")
        print(f"Friends' password (saved in {S.pw_file.name}): {S.pw_file.read_text('utf-8').strip()}")
    return S.pw_file.read_text(encoding="utf-8").strip()


def owner_key() -> str:
    if not S.key_file.exists():
        _make_secret_file(S.key_file, secrets.token_urlsafe(24))
        log.info("made a new owner_key.txt")
    k = S.key_file.read_text(encoding="utf-8").strip()
    return k if len(k) >= 24 else ""


def secret() -> str:
    if not S.secret_file.exists():
        _make_secret_file(S.secret_file, secrets.token_hex(32))
    return S.secret_file.read_text(encoding="utf-8").strip()


def friend_token() -> str:
    return hmac.new(secret().encode(), ("friend:" + friend_pw()).encode(), hashlib.sha256).hexdigest()[:40]


def owner_token() -> str:
    return hmac.new(secret().encode(), ("owner:" + owner_key()).encode(), hashlib.sha256).hexdigest()[:40]


_fails: dict = {}
_fail_lock = threading.Lock()


def login_wait(ip: str) -> int:
    now = time.time()
    with _fail_lock:
        t = [x for x in _fails.get(ip, ()) if now - x < LOGIN_WINDOW]
        if t:
            _fails[ip] = t
        else:
            _fails.pop(ip, None)
        return int(t[-LOGIN_MAX] + LOGIN_WINDOW - now) + 1 if len(t) >= LOGIN_MAX else 0


def login_failed(ip: str) -> None:
    now = time.time()
    with _fail_lock:
        if len(_fails) > 20000:
            for k in [k for k, v in _fails.items() if not v or now - v[-1] >= LOGIN_WINDOW]:
                del _fails[k]
        _fails[ip] = [x for x in _fails.get(ip, ()) if now - x < LOGIN_WINDOW] + [now]


# ---------------------------------------------------------------- catalog in memory
class Catalog:
    def __init__(self, data: dict):
        self.videos = data.get("videos") or []
        self.built = data.get("built", "")
        self.by_id = {v["id"]: v for v in self.videos}
        self.series = {}
        for s in data.get("series") or []:
            s = dict(s)
            s["vids"] = [self.by_id[i] for i in s.get("videos", []) if i in self.by_id]
            self.series[s["slug"]] = s
        self.other = [v for v in self.videos if not v.get("series")]
        self.people, self.tags, self.years = {}, {}, {}
        for v in self.videos:
            for p in v["people"]:
                k = slugify(p["name"])
                ent = self.people.setdefault(k, {"key": k, "name": p["name"], "roles": {}, "vids": []})
                if v not in ent["vids"]:
                    ent["vids"].append(v)
                if p["role"]:
                    ent["roles"][p["role"]] = ent["roles"].get(p["role"], 0) + 1
            for t in v["tags"]:
                k = slugify(t)
                ent = self.tags.setdefault(k, {"key": k, "name": t, "vids": []})
                ent["vids"].append(v)
            if v["year"]:
                self.years.setdefault(v["year"], []).append(v)

    def series_title(self, v) -> str:
        s = self.series.get(v.get("series") or "")
        return s["title"] if s else ""

    def roles_of(self, v, key) -> list:
        return [p["role"] for p in v["people"] if slugify(p["name"]) == key and p["role"]]


class Holder:
    """Keeps the catalog in memory and reloads it when catalog.json changes (checked at most every 2 s)."""

    def __init__(self):
        self.cat = Catalog({})
        self.mtime = None
        self.checked = 0.0
        self.lock = threading.Lock()

    def get(self) -> Catalog:
        now = time.time()
        if now - self.checked > 2:
            with self.lock:
                self.checked = now
                try:
                    m = S.catalog.stat().st_mtime
                except OSError:
                    m = None
                if m != self.mtime:
                    data = read_json(S.catalog, {}) or {}
                    self.cat = Catalog(data)
                    self.mtime = m
                    log.info("catalog loaded: %d videos, %d series", len(self.cat.videos), len(self.cat.series))
        return self.cat


HOLD = Holder()


class Stills:
    """Which stills exist, looked at again at most every 20 s, so new stills show without a restart."""

    def __init__(self):
        self.map, self.checked, self.lock = {}, 0.0, threading.Lock()

    def get(self, vid: str) -> dict:
        now = time.time()
        if now - self.checked > 20:
            with self.lock:
                self.checked = now
                m = {}
                try:
                    for d in os.scandir(S.stills):
                        if d.is_dir() and re.fullmatch(r"[0-9a-f]{10}", d.name):
                            names = set(os.listdir(d.path))
                            m[d.name] = {"n": sum(1 for i in range(1, 5) if f"{i}.jpg" in names),
                                         "v": int(os.stat(d.path).st_mtime)}
                except OSError:
                    pass
                self.map = m
        return self.map.get(vid) or {"n": 0, "v": 0}


STILLS = Stills()


def still_url(v, n=1, thumb=False) -> str:
    s = STILLS.get(v["id"])
    if s["n"] >= n:
        return f"/still/{v['id']}/{'t' if thumb else ''}{n}.jpg?v={s['v']}"
    return ""


def pic_url(v, thumb=True) -> str:
    return still_url(v, 1, thumb) or (f"/poster/v/{v['id']}" if v.get("poster") else "")


class Collections:
    def __init__(self):
        self.key, self.list = None, []

    def get(self, cat: Catalog) -> list:
        try:
            m = S.collections_file.stat().st_mtime
        except OSError:
            m = None
        key = (m, id(cat))
        if key != self.key:
            self.key = key
            self.list = self.build(cat)
        return self.list

    def build(self, cat: Catalog) -> list:
        raw = read_json(S.collections_file, None)
        if raw is None:
            return []
        items = raw.get("collections") if isinstance(raw, dict) else raw
        out, seen = [], set()
        by_title = {}
        for v in cat.videos:
            by_title.setdefault(norm(v["title"]), v)
        for c in items or []:
            if not isinstance(c, dict) or not c.get("title"):
                continue
            slug = slugify(c.get("slug") or c["title"])
            if slug in seen:
                continue
            seen.add(slug)
            vids = []
            for ref in c.get("videos") or []:
                v = cat.by_id.get(str(ref)) or by_title.get(norm(str(ref)))
                if v and v not in vids:
                    vids.append(v)
                elif not v:
                    log.warning("collection %s: no video %r", slug, ref)
            rule = c.get("rule") or {}
            if isinstance(rule, dict) and rule:
                found = []
                for v in cat.videos:
                    ok = True
                    if "tag" in rule:
                        ok &= any(norm(t) == norm(rule["tag"]) for t in v["tags"])
                    if "person" in rule:
                        ok &= any(norm(p["name"]) == norm(rule["person"]) for p in v["people"])
                    if "role" in rule:
                        ok &= any(norm(p["role"]) == norm(rule["role"]) for p in v["people"])
                    if "series" in rule:
                        ok &= bool(v["series"]) and (v["series"] == slugify(rule["series"])
                                                     or norm(cat.series_title(v)) == norm(rule["series"]))
                    if "year" in rule:
                        ok &= v["year"] == str(rule["year"])
                    if ok:
                        found.append(v)
                found.sort(key=lambda v: (v["date"] or "9999", v["title"]))
                vids += [v for v in found if v not in vids]
            out.append({"slug": slug, "title": str(c["title"])[:120], "line": str(c.get("line") or "")[:200], "vids": vids})
        log.info("collections loaded: %d", len(out))
        return out


COLLS = Collections()


# ---------------------------------------------------------------- picks, progress, requests
class Picks:
    def __init__(self):
        self.lock = threading.Lock()

    def ids(self) -> list:
        data = read_json(S.picks, []) or []
        return [x["id"] for x in data if isinstance(x, dict) and "id" in x]

    def toggle(self, vid: str, on: bool) -> None:
        with self.lock:
            data = [x for x in (read_json(S.picks, []) or []) if isinstance(x, dict) and x.get("id") != vid]
            if on:
                data.insert(0, {"id": vid, "at": datetime.now().isoformat(timespec="seconds")})
            write_json(S.picks, data)


PICKS = Picks()


class Progress:
    """Where each browser left off, keyed by a random browser id cookie."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = None

    def _load(self):
        if self.data is None:
            self.data = read_json(S.progress, {}) or {}
        return self.data

    def get(self, bid: str, vid: str) -> dict:
        with self.lock:
            return dict(self._load().get(bid, {}).get(vid) or {})

    def save(self, bid: str, vid: str, part: int, pos: float, dur: float, total: float, before: float) -> None:
        frac = (before + pos) / total if total > 0 else 0
        with self.lock:
            d = self._load()
            d.setdefault(bid, {})[vid] = {"part": part, "pos": round(pos, 1), "frac": round(frac, 4), "at": int(time.time())}
            write_json(S.progress, d)

    def mine(self, bid: str) -> list:
        with self.lock:
            rows = list((self._load().get(bid) or {}).items())
        rows = [(k, v) for k, v in rows if 0.02 <= float(v.get("frac") or 0) <= 0.95]
        rows.sort(key=lambda kv: -int(kv[1].get("at") or 0))
        return rows


PROGRESS = Progress()


class Requests:
    """requests.jsonl: friends' requests (kind 'request') and 'I'm interested' clicks (kind 'interest')."""

    def __init__(self):
        self.lock = threading.Lock()

    def all(self) -> list:
        out = []
        try:
            with open(S.requests, encoding="utf-8") as f:
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
        except FileNotFoundError:
            pass
        return out

    def open_rows(self, kind=None) -> list:
        return [r for r in self.all() if r.get("status") == "open" and (kind is None or r.get("kind") == kind)]

    def _append(self, row: dict) -> None:
        with open(S.requests, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        try:
            os.chmod(S.requests, 0o600)
        except OSError:
            pass

    def add_request(self, who: str, text: str, matches: list) -> str:
        with self.lock:
            rows = self.all()
            today = datetime.now().date().isoformat()
            mine = [r for r in rows if r.get("kind") == "request" and r.get("who") == who]
            if any(r.get("status") == "open" and norm(r.get("text", "")) == norm(text) for r in mine):
                return "duplicate"
            if sum(1 for r in mine if str(r.get("at", "")).startswith(today)) >= REQUESTS_PER_DAY:
                return "limit"
            self._append({"id": secrets.token_hex(4), "kind": "request", "at": datetime.now().isoformat(timespec="seconds"),
                          "who": who, "text": text, "matches": [m["name"] for m in matches][:6], "status": "open"})
            return "added"

    def add_interest(self, who: str, v: dict) -> str:
        with self.lock:
            if any(r.get("kind") == "interest" and r.get("status") == "open" and r.get("who") == who and r.get("video") == v["id"]
                   for r in self.all()):
                return "already"
            self._append({"id": secrets.token_hex(4), "kind": "interest", "at": datetime.now().isoformat(timespec="seconds"),
                          "who": who, "video": v["id"], "title": v["title"],
                          "format": os.path.splitext(v["parts"][0]["rel"])[1].lstrip(".").upper(), "status": "open"})
            return "added"

    def interested(self, who: str, vid: str) -> bool:
        return any(r.get("kind") == "interest" and r.get("status") == "open" and r.get("who") == who and r.get("video") == vid
                   for r in self.all())

    def remove(self, rid: str) -> bool:
        with self.lock:
            rows, hit = self.all(), False
            for r in rows:
                if r.get("id") == rid and r.get("status") == "open":
                    r["status"], r["removed_at"], hit = "removed", datetime.now().isoformat(timespec="seconds"), True
            if hit:
                tmp = S.requests.with_name(S.requests.name + ".tmp")
                tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), "utf-8")
                os.replace(tmp, S.requests)
            return hit


REQS = Requests()


# ---------------------------------------------------------------- matching and search
STOP = set("""a an and any anything are at be by can could did do does for from get got have i if in is it me more my of on
or please some something that the this to want was we what with would you your all every videos video one ones there
like see watch""".split())


def find_matches(cat: Catalog, text: str, n: int = 6) -> list:
    """What is already here for a request: series, people, tags and videos named in the text."""
    q = norm(text)
    words = [w for w in q.split() if w not in STOP and len(w) >= 3]
    if not words:
        return []
    padded = f" {q} "

    def score(name) -> int:
        nn = norm(name)
        if not nn:
            return 0
        nw = nn.split()
        if len(nn) >= 4 and f" {nn} " in padded:
            return 3 if len(nw) > 1 else 2   # the whole name is in the text (one-word names count for less)
        hits = sum(1 for w in words if any(x.startswith(w) for x in nw))
        if hits == len(words):
            return 2
        covered = sum(1 for x in nw if any(x.startswith(w) or w.startswith(x) for w in words if len(x) >= 3))
        if len(nw) >= 2 and covered >= max(2, -(-len(nw) * 3 // 5)):
            return 2
        return 0

    found = []
    for s in cat.series.values():
        sc = score(s["title"])
        if sc:
            found.append((sc, 0, s["title"], plural(len(s["vids"]), "video"), f"/series/{s['slug']}"))
    for p in cat.people.values():
        sc = score(p["name"])
        if sc:
            found.append((sc, 1, p["name"], plural(len(p["vids"]), "video"), f"/people/{p['key']}"))
    for t in cat.tags.values():
        sc = score(t["name"])
        if sc >= 2:
            found.append((sc, 2, t["name"], plural(len(t["vids"]), "video"), f"/search?tag={t['key']}"))
    for v in cat.videos:
        sc = score(v["title"])
        if sc:
            found.append((sc, 3, v["title"], " · ".join(x for x in (cat.series_title(v), fmt_date(v["date"])) if x) or "Video",
                          f"/v/{v['id']}"))
    found.sort(key=lambda x: (-x[0], x[1], x[2].lower()))
    return [{"name": f[2], "line": f[3], "url": f[4]} for f in found[:n]]


def haystack(cat: Catalog, v) -> str:
    return norm(" ".join([v["title"], cat.series_title(v), v["date"], v["place"], v["notes"], " ".join(v["tags"])]
                         + [p["name"] + " " + p["role"] for p in v["people"]]))


def search(cat: Catalog, q: str):
    terms = norm(q).split()
    if not terms:
        return [], [], []
    vids = [v for v in cat.videos if all(t in haystack(cat, v) for t in terms)]
    series = [s for s in cat.series.values() if all(t in norm(s["title"]) for t in terms)]
    people = [p for p in cat.people.values() if all(t in norm(p["name"]) for t in terms)]
    return vids, series, people


def suggest(cat: Catalog, q: str) -> list:
    ql = norm(q)[:60]
    terms = ql.split()
    if len(ql) < 2 or not terms:
        return []

    def hit(name) -> bool:
        words = norm(name).split()
        return all(any(w.startswith(t) for w in words) for t in terms)

    def rank(name):
        return (0 if norm(name).startswith(ql) else 1, name.lower())

    out = []
    for s in sorted((s for s in cat.series.values() if hit(s["title"])), key=lambda s: rank(s["title"]))[:4]:
        out.append({"kind": "Series", "label": s["title"], "sub": plural(len(s["vids"]), "video"), "url": f"/series/{s['slug']}"})
    for v in sorted((v for v in cat.videos if hit(v["title"])), key=lambda v: rank(v["title"]))[:5]:
        out.append({"kind": "Video", "label": v["title"], "sub": cat.series_title(v) or fmt_date(v["date"]), "url": f"/v/{v['id']}"})
    for p in sorted((p for p in cat.people.values() if hit(p["name"])), key=lambda p: rank(p["name"]))[:4]:
        out.append({"kind": "Person", "label": p["name"], "sub": plural(len(p["vids"]), "video"), "url": f"/people/{p['key']}"})
    for t in sorted((t for t in cat.tags.values() if hit(t["name"])), key=lambda t: rank(t["name"]))[:3]:
        out.append({"kind": "Tag", "label": t["name"], "sub": plural(len(t["vids"]), "video"), "url": f"/search?tag={t['key']}"})
    for c in [c for c in COLLS.get(cat) if hit(c["title"])][:2]:
        out.append({"kind": "Collection", "label": c["title"], "sub": plural(len(c["vids"]), "video"), "url": f"/collection/{c['slug']}"})
    return out


# ---------------------------------------------------------------- subtitles
_TS = re.compile(r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})")


def _vtt_ts(m) -> str:
    h, mi, s, ms = int(m.group(1) or 0), int(m.group(2)), int(m.group(3)), (m.group(4) + "00")[:3]
    return f"{h:02d}:{mi:02d}:{s:02d}.{ms}"


def srt_to_vtt(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿")
    if text.lstrip().startswith("WEBVTT"):
        return text if text.endswith("\n") else text + "\n"
    out = ["WEBVTT", ""]
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.split("\n")
        for i, line in enumerate(lines):
            if "-->" in line:
                a, b = line.split("-->", 1)
                ma, mb = _TS.search(a), _TS.search(b)
                if ma and mb:
                    out.append(f"{_vtt_ts(ma)} --> {_vtt_ts(mb)}")
                    out += [x for x in lines[i + 1:] if x.strip()]
                    out.append("")
                break
    return "\n".join(out) + "\n"


def read_text_any(p: Path) -> str:
    raw = p.read_bytes()[:5_000_000]
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------- look
CSS = """
:root{--bg:#0e0e10;--panel:#18181c;--panel-2:#222228;--line:#2c2c33;--text:#f2f0ec;--text-2:#b9b6b0;--muted:#8d8a85;
 --accent:#f5b942;--accent-ink:#1a1408;--font:-apple-system,BlinkMacSystemFont,"SF Pro Text","Helvetica Neue",Arial,sans-serif}
*{box-sizing:border-box}
html{font-size:18px;-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font-family:var(--font);line-height:1.45}
a{color:inherit;text-decoration:none}
a:hover{color:#fff}
:focus{outline:none}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px;border-radius:4px}
.wrap{width:90%;margin:0 auto}
@media (max-width:800px){.wrap{width:auto;margin:0 16px}}
h1,h2,h3{font-weight:800;letter-spacing:-.01em;margin:0;line-height:1.15}
.small{font-size:.9rem;color:var(--muted)}
.dim{color:var(--text-2)}
header.top{position:sticky;top:0;z-index:30;background:rgba(14,14,16,.92);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);border-bottom:1px solid #1d1d22}
header.top .wrap{display:flex;align-items:center;gap:14px 28px;min-height:64px;flex-wrap:wrap;padding:8px 0}
header.top .site{font-weight:850;font-size:1.25rem;white-space:nowrap;color:#fff}
nav.menu{display:flex;gap:4px 22px;flex-wrap:wrap}
nav.menu a{color:var(--text-2);font-weight:600;padding:6px 0;border-bottom:2px solid transparent}
nav.menu a:hover{color:#fff}
nav.menu a.on{color:var(--accent);border-bottom-color:var(--accent)}
.searchbox{position:relative;flex:1 1 260px;max-width:440px;margin-left:auto}
.searchbox input{width:100%}
header.top .who{color:var(--muted);white-space:nowrap;font-size:.95rem}
header.top .who a{color:var(--text-2);margin-left:10px}
.mmenu{display:none}
@media (max-width:800px){
 header.top .wrap{flex-wrap:nowrap;min-height:52px;padding:6px 0;gap:12px;margin:0 16px;width:auto}
 header.top nav.menu,header.top .searchbox,header.top .who{display:none}
 header.top .site{font-size:1.1rem;overflow:hidden;text-overflow:ellipsis}
 .mmenu{display:block;margin-left:auto}
 .mmenu summary{list-style:none;cursor:pointer;padding:7px 14px;border:1px solid var(--line);border-radius:8px;font-weight:700;font-size:.95rem}
 .mmenu summary::-webkit-details-marker{display:none}
 .mmenu[open] summary{background:var(--panel-2)}
 .mpanel{position:absolute;left:0;right:0;top:100%;background:#121215;border-bottom:1px solid var(--line);padding:14px 16px 18px;display:grid;gap:14px}
 .mpanel nav{display:flex;flex-wrap:wrap;gap:8px}
 .mpanel nav a{padding:8px 14px;border-radius:8px;background:var(--panel);font-weight:600}
 .mpanel nav a.on{color:var(--accent-ink);background:var(--accent)}
 .mpanel input{width:100%}
 .mpanel .mwho{margin:0;color:var(--text-2)}.mpanel .mwho a{text-decoration:underline}
}
input[type=search],input[type=text],input[type=password],select{font:inherit;font-size:1rem;color:var(--text);background:var(--panel-2);border:1px solid #34343c;border-radius:6px;min-height:42px;padding:6px 12px}
select{padding-right:30px;-webkit-appearance:none;appearance:none;background-image:linear-gradient(45deg,transparent 50%,var(--text-2) 50%),linear-gradient(135deg,var(--text-2) 50%,transparent 50%);background-position:calc(100% - 17px) 50%,calc(100% - 12px) 50%;background-size:5px 5px;background-repeat:no-repeat}
input::placeholder{color:var(--muted)}
ul.sugg{position:absolute;top:calc(100% + 4px);left:0;right:0;z-index:40;list-style:none;margin:0;padding:4px 0;background:var(--panel-2);border:1px solid #34343c;border-radius:8px;box-shadow:0 12px 32px rgba(0,0,0,.6);max-height:70vh;overflow-y:auto}
ul.sugg li{padding:9px 14px;cursor:pointer;display:flex;gap:12px;align-items:baseline}
ul.sugg li .k{font-size:.85rem;color:var(--muted);min-width:5.5rem}
ul.sugg li .s{color:var(--muted);margin-left:auto;white-space:nowrap;font-size:.85rem}
ul.sugg li[aria-selected=true],ul.sugg li:hover{background:#30303a}
button,.btn{font:inherit;font-size:1rem;font-weight:700;min-height:46px;padding:0 22px;border-radius:6px;border:0;cursor:pointer;display:inline-flex;align-items:center;gap:8px;white-space:nowrap;background:rgba(255,255,255,.16);color:#fff}
button:hover,.btn:hover{background:rgba(255,255,255,.26);color:#fff}
.btn.primary,button.primary{background:var(--accent);color:var(--accent-ink)}
.btn.primary:hover,button.primary:hover{background:#ffcb5e;color:var(--accent-ink)}
.actions{display:flex;flex-wrap:wrap;gap:12px;align-items:center}
.actions form{margin:0}
.needs .if-cant{display:none}.needs.cant .if-cant{display:block}.needs.cant .if-can{display:none}
.cantplay{max-width:640px}
.cantplay p{margin:0 0 10px;color:var(--text-2)}
.cantplay form{margin:0}
p.sent{color:var(--accent);font-weight:600}
.hero{position:relative;margin:24px 0 8px;border-radius:10px;overflow:hidden;background:var(--panel)}
.hero .art{display:block;width:100%;aspect-ratio:21/9;max-height:72vh;object-fit:cover}
.hero .shade{position:absolute;inset:0;background:linear-gradient(90deg,rgba(8,8,10,.92) 0%,rgba(8,8,10,.7) 32%,rgba(8,8,10,0) 65%),linear-gradient(0deg,rgba(8,8,10,.85) 0%,rgba(8,8,10,0) 45%)}
.hero .over{position:absolute;left:0;bottom:0;padding:0 0 40px 44px;max-width:58%}
.hero h1{font-size:clamp(2rem,4.2vw,3.6rem);font-weight:850;text-shadow:0 2px 16px rgba(0,0,0,.6)}
.hero .meta{margin:10px 0 2px;font-size:1.1rem;color:#e6e3de}
.hero .people{margin:0 0 20px;color:var(--text-2)}
.hero .tc{aspect-ratio:21/9;max-height:72vh}
@media (max-width:800px){
 .hero{border-radius:8px;margin-top:14px;overflow:visible;background:transparent}
 .hero .art,.hero .tc{aspect-ratio:16/9;border-radius:8px}
 .hero .shade{display:none}
 .hero .over{position:static;max-width:none;padding:14px 0 8px}
}
.tc{display:flex;flex-direction:column;justify-content:flex-end;align-items:flex-start;padding:7% 8%;color:#f2efe9;overflow:hidden;width:100%;height:100%}
.tc b{font-weight:850;font-size:1.15rem;line-height:1.12;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;max-width:100%}
.tc span{margin-top:.3em;font-size:.82rem;opacity:.75;white-space:nowrap}
@media (max-width:800px){.tc{padding:8px 10px}.tc b{font-size:.92rem}.tc span{font-size:.72rem}}
.tc.big b{font-size:clamp(2.2rem,5vw,4.4rem);-webkit-line-clamp:3}
.tc.big span{font-size:1.2rem}
.shelf{margin:38px 0 0;position:relative}
.shelf .head{display:flex;align-items:baseline;gap:16px;margin:0 0 12px;flex-wrap:wrap}
.shelf h2{font-size:1.4rem}
.shelf .head p.sub{margin:0;color:var(--text-2);font-size:1rem}
.shelf .head a.all{margin-left:auto;color:var(--text-2);font-weight:600;font-size:.95rem}
.shelf .head a.all:hover{color:#fff}
.row{display:grid;grid-auto-flow:column;grid-auto-columns:calc((100% - 4*16px)/5);gap:16px;overflow-x:auto;scroll-behavior:smooth;scroll-snap-type:x mandatory;scrollbar-width:none;padding:6px 0 10px}
.row::-webkit-scrollbar{display:none}
.row > *{scroll-snap-align:start}
@media (max-width:1200px){.row{grid-auto-columns:calc((100% - 3*16px)/4)}}
@media (max-width:800px){.row{grid-auto-columns:44%;gap:12px}
 .shelf .head{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 12px}.shelf .head p.sub{grid-column:1/-1;grid-row:2}}
.arrow{position:absolute;top:50px;bottom:12px;width:52px;z-index:5;display:flex;align-items:center;justify-content:center;min-height:0;padding:0;border-radius:0;background:linear-gradient(90deg,rgba(14,14,16,.95),rgba(14,14,16,0));font-size:2rem;font-weight:400;color:#fff}
.arrow.l{left:-8px}
.arrow.r{right:-8px;background:linear-gradient(270deg,rgba(14,14,16,.95),rgba(14,14,16,0))}
.arrow[hidden]{display:none}
@media (hover:none){.arrow{display:none}}
.card{display:block;min-width:0;color:var(--text)}
.card .pic{position:relative;aspect-ratio:16/9;border-radius:6px;overflow:hidden;background:var(--panel);transition:transform .18s ease,box-shadow .18s ease}
.card .pic img{display:block;width:100%;height:100%;object-fit:cover}
.card:hover .pic,.card:focus-visible .pic{transform:scale(1.04);box-shadow:0 10px 28px rgba(0,0,0,.55)}
.card:focus-visible{outline:none}
.card:focus-visible .pic{outline:3px solid var(--accent);outline-offset:2px}
.card .badges{position:absolute;top:7px;left:7px;right:7px;display:flex;flex-wrap:wrap;gap:4px}
.card .badges span{background:rgba(10,10,12,.78);color:#f2f0ec;font-size:.72rem;font-weight:700;line-height:1;padding:5px 6px;border-radius:3px}
.card .t{display:block;margin-top:9px;font-weight:750;font-size:1rem;line-height:1.25;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card .s,.card .c{display:block;font-size:.88rem;color:var(--text-2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.card .c{color:var(--muted)}
.card .play{position:absolute;right:8px;bottom:8px;width:34px;height:34px;border-radius:50%;background:rgba(10,10,12,.78);display:flex;align-items:center;justify-content:center;color:var(--accent);font-size:.95rem;line-height:1}
.card .prog{position:absolute;left:0;right:0;bottom:0;height:5px;background:rgba(255,255,255,.25)}
.card .prog i{display:block;height:100%;background:var(--accent)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:26px 18px;margin:18px 0 0}
.grid > [hidden]{display:none}
@media (max-width:800px){.grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:20px 12px}}
.phead{margin:30px 0 8px}
.phead h1{font-size:clamp(2rem,3.6vw,3rem)}
.phead p{margin:8px 0 0;color:var(--text-2)}
.filters{display:flex;flex-wrap:wrap;gap:10px 12px;align-items:center;margin:22px 0 0}
.filters .count{color:var(--muted);font-size:.9rem;margin-left:4px}
.filters a.clear{color:var(--text-2);font-size:.9rem;font-weight:600}
@media (max-width:800px){.filters select{flex:1 1 45%;min-width:0}}
.rolebtns{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0 0}
.rolebtns button{min-height:38px;padding:0 14px;font-size:.92rem}
.rolebtns button[aria-pressed=true]{background:var(--accent);color:var(--accent-ink)}
.banner{position:relative;margin:20px 0 0;border-radius:10px;overflow:hidden;background:var(--panel)}
.banner .art{display:block;width:100%;aspect-ratio:21/9;max-height:62vh;object-fit:cover}
.banner .tc{aspect-ratio:21/9;max-height:62vh}
.banner .shade{position:absolute;inset:0;background:linear-gradient(0deg,rgba(8,8,10,.9) 0%,rgba(8,8,10,.25) 45%,rgba(8,8,10,0) 70%)}
.rhead{margin:-150px 0 0;position:relative;padding:0 44px}
.rhead h1{font-size:clamp(2rem,4vw,3.4rem);text-shadow:0 2px 16px rgba(0,0,0,.6)}
.rhead .meta{margin:10px 0 20px;color:#e6e3de;font-size:1.05rem}
@media (max-width:800px){.banner .art,.banner .tc{aspect-ratio:16/9}.rhead{margin:14px 0 0;padding:0}.banner .shade{display:none}}
.strip{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:30px 0 0}
.strip button{padding:0;min-height:0;border-radius:6px;overflow:hidden;background:var(--panel);aspect-ratio:16/9;display:block;width:100%}
.strip img{display:block;width:100%;height:100%;object-fit:cover}
@media (max-width:800px){.strip{grid-template-columns:repeat(2,1fr)}}
.section{margin:40px 0 0}
.section h2{font-size:1.4rem;margin:0 0 14px}
.people{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:12px}
.people a{display:block;background:var(--panel);border-radius:6px;padding:14px 16px}
.people a:hover{background:var(--panel-2)}
.people .n{display:block;font-weight:750;font-size:1.08rem;line-height:1.25}
.people .r{display:block;color:var(--text-2);font-size:.9rem;margin-top:3px}
.tags{display:flex;flex-wrap:wrap;gap:8px}
.tags a{background:var(--panel);border-radius:999px;padding:6px 14px;color:var(--text-2);font-weight:600}
.tags a:hover{background:var(--panel-2);color:#fff}
.notes{white-space:pre-wrap;color:var(--text-2);max-width:60rem}
.pick button{background:transparent;border:1px solid #44444c}
.pick button[aria-pressed=true]{background:#2a2a30}
.lightbox{position:fixed;inset:0;z-index:60;background:rgba(4,4,6,.94);display:flex;align-items:center;justify-content:center}
.lightbox img{max-width:94vw;max-height:88vh;border-radius:4px}
.lightbox button{position:absolute;top:50%;transform:translateY(-50%);background:rgba(255,255,255,.12);font-size:2rem;min-height:64px;width:56px;justify-content:center;padding:0}
.lightbox .p{left:16px}.lightbox .n{right:16px}
.lightbox .x{top:24px;right:20px;transform:none;font-size:1.4rem;min-height:46px;width:46px}
.foot{margin:50px 0 40px;font-size:.9rem;color:var(--muted)}
ul.names{list-style:none;padding:0;margin:18px 0 0;columns:16rem;column-gap:28px}
ul.names li{break-inside:avoid;padding:5px 0;font-size:1.05rem}
ul.names .k{color:var(--muted);font-size:.85rem;margin-left:6px}
ul.names li[hidden]{display:none}
.yeargrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:12px;margin-top:18px}
.yeargrid a{background:var(--panel);border-radius:6px;padding:16px 18px}
.yeargrid a:hover{background:var(--panel-2)}
.yeargrid b{display:block;font-size:1.6rem;font-weight:850}
.yeargrid span{color:var(--muted);font-size:.9rem}
.login{max-width:420px;margin:12vh auto 0;background:var(--panel);border-radius:10px;padding:36px 34px}
.login h1{font-size:1.8rem;margin-bottom:18px}
.login label{display:block;margin:16px 0 6px;color:var(--text-2);font-weight:600}
.login input{width:100%}
.login button{margin-top:24px;width:100%;justify-content:center}
.err{color:#ff8f7a;font-weight:600}
.empty{color:var(--text-2);margin:16px 0 0}
.wish{margin:40px 0 0;max-width:760px;background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:20px 22px}
.wish h2{font-size:1.3rem;margin:0 0 4px}
.wish>p{margin:0 0 14px;color:var(--text-2)}
.wish form{display:flex;gap:10px;flex-wrap:wrap;margin:0}
.wish input[type=text]{flex:1 1 320px;min-height:46px}
.wmatch{margin:16px 0 0}
.wmatch[hidden]{display:none}
.wmatch h3{font-size:1rem;font-weight:700;color:var(--text-2);margin:0 0 4px}
.wmatch ul{list-style:none;padding:0;margin:0}
.wmatch li a{display:block;padding:9px 0;border-top:1px solid var(--line);color:var(--text-2)}
.wmatch li a .n{color:var(--accent);font-weight:700}
ul.asks{list-style:none;padding:0;margin:8px 0 0;max-width:900px}
ul.asks li{padding:10px 0;border-bottom:1px solid var(--line);display:flex;gap:6px 16px;flex-wrap:wrap;align-items:baseline}
ul.asks li .tx{flex:1 1 300px;overflow-wrap:anywhere}
ul.asks li .k{color:var(--muted);font-size:.9rem;white-space:nowrap}
ul.asks form{margin:0}
ul.asks button{min-height:34px;padding:0 12px;font-size:.85rem}
.player{margin:22px 0 0}
.player video{display:block;width:100%;max-height:70vh;background:#000;border-radius:8px}
.player .under{margin-top:16px}
.player h1{font-size:1.7rem}
.player .meta{margin:6px 0 0;color:var(--text-2)}
.parts,.chapters{display:flex;flex-wrap:wrap;gap:10px;margin-top:16px;align-items:center}
.parts button[aria-current=true]{background:var(--accent);color:var(--accent-ink)}
.chapters .lab{color:var(--muted);font-size:.9rem;margin-right:4px}
.chapters button{min-height:38px;padding:0 14px;font-size:.92rem}
.chapters button .ct{color:var(--muted);font-weight:600;margin-left:4px}
.note{margin-top:14px;padding:12px 16px;border-radius:6px;background:var(--panel);color:var(--text);max-width:60rem}
.vstatus{margin:12px 0 0;padding:12px 16px;background:var(--panel);border-radius:8px;display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px}
.vstatus[hidden]{display:none}
.vstatus #vagain{display:none}.vstatus.end #vagain{display:inline-flex}
table.act{border-collapse:collapse;width:100%;margin-top:12px;font-size:.95rem}
table.act th,table.act td{text-align:left;padding:7px 12px 7px 0;border-bottom:1px solid var(--line);vertical-align:top}
table.act th{color:var(--muted);font-weight:600}
table.act form{margin:0}table.act button{min-height:34px;padding:0 12px;font-size:.85rem}
code.share{background:var(--panel-2);padding:3px 8px;border-radius:4px;font-size:.95rem;overflow-wrap:anywhere}
@media (prefers-reduced-motion:reduce){*{transition:none!important;scroll-behavior:auto!important}.card:hover .pic{transform:none}}
"""

JS_COMMON = r"""
document.documentElement.classList.add('js');
[].forEach.call(document.querySelectorAll('[data-needs]'),function(el){var ok=false;
 try{ok=!!document.createElement('video').canPlayType(el.getAttribute('data-needs'));}catch(x){}
 el.classList.add(ok?'can':'cant');});
(function(){
 var box=document.querySelector('.searchbox'); if(!box) return;
 var inp=box.querySelector('input[type=search]'), ul=box.querySelector('ul.sugg'), items=[], act=-1, timer=null, seq=0;
 function close(){ul.hidden=true;ul.innerHTML='';items=[];act=-1;inp.setAttribute('aria-expanded','false');}
 function mark(){for(var i=0;i<ul.children.length;i++){ul.children[i].setAttribute('aria-selected',i===act?'true':'false');}}
 function show(list){ul.innerHTML='';items=list;act=-1; if(!list.length){close();return;}
  list.forEach(function(it,i){var li=document.createElement('li');li.id='sg'+i;li.setAttribute('role','option');
   var k=document.createElement('span');k.className='k';k.textContent=it.kind;
   var l=document.createElement('span');l.textContent=it.label;
   var s=document.createElement('span');s.className='s';s.textContent=it.sub||'';
   li.appendChild(k);li.appendChild(l);li.appendChild(s);
   li.addEventListener('mousedown',function(ev){ev.preventDefault();location.href=it.url;});ul.appendChild(li);});
  ul.hidden=false;inp.setAttribute('aria-expanded','true');}
 inp.addEventListener('input',function(){clearTimeout(timer);var q=inp.value.trim(); if(q.length<2){close();return;}
  timer=setTimeout(function(){var my=++seq;
   fetch('/suggest?q='+encodeURIComponent(q),{credentials:'same-origin'}).then(function(r){return r.ok?r.json():[];})
   .then(function(d){if(my===seq) show(d);}).catch(function(){});},120);});
 inp.addEventListener('keydown',function(ev){ if(ul.hidden) return;
  if(ev.key==='ArrowDown'){ev.preventDefault();act=Math.min(act+1,items.length-1);mark();}
  else if(ev.key==='ArrowUp'){ev.preventDefault();act=Math.max(act-1,-1);mark();}
  else if(ev.key==='Enter'&&act>=0){ev.preventDefault();location.href=items[act].url;}
  else if(ev.key==='Escape'){close();}});
 inp.addEventListener('blur',function(){setTimeout(close,150);});
})();
(function(){
 document.querySelectorAll('section.wish').forEach(function(sec){
  var inp=sec.querySelector('input[name=text]'), box=sec.querySelector('.wmatch'); if(!inp||!box) return;
  var ul=box.querySelector('ul'), timer=null, seq=0;
  function show(list){ul.innerHTML='';
   list.forEach(function(it){var li=document.createElement('li'), a=document.createElement('a');a.href=it.url;
    var n=document.createElement('span');n.className='n';n.textContent=it.name;
    a.appendChild(n);a.appendChild(document.createTextNode(' · '+it.line));li.appendChild(a);ul.appendChild(li);});
   box.hidden=!list.length;}
  function run(){var q=inp.value.trim(), my=++seq; if(q.length<3){show([]);return;}
   fetch('/match?q='+encodeURIComponent(q.slice(0,300)),{credentials:'same-origin'}).then(function(r){return r.ok?r.json():[];})
   .then(function(d){if(my===seq) show(d);}).catch(function(){});}
  inp.addEventListener('input',function(){clearTimeout(timer);timer=setTimeout(run,250);});
  if(inp.value.trim().length>=3) run();});
})();
(function(){
 document.querySelectorAll('.shelf').forEach(function(sh){
  var row=sh.querySelector('.row'), l=sh.querySelector('.arrow.l'), r=sh.querySelector('.arrow.r'); if(!row||!l||!r) return;
  function upd(){l.hidden=row.scrollLeft<4; r.hidden=row.scrollLeft+row.clientWidth>=row.scrollWidth-4;}
  l.addEventListener('click',function(){row.scrollBy({left:-row.clientWidth*0.9});});
  r.addEventListener('click',function(){row.scrollBy({left:row.clientWidth*0.9});});
  row.addEventListener('scroll',upd,{passive:true}); window.addEventListener('resize',upd); upd();});
})();
(function(){
 var btns=[].slice.call(document.querySelectorAll('.strip button[data-full]')); if(!btns.length) return;
 btns.forEach(function(b,i){b.addEventListener('click',function(){open(i,b);});});
 function open(i,from){
  var d=document.createElement('div');d.className='lightbox';d.setAttribute('role','dialog');d.setAttribute('aria-modal','true');
  var im=document.createElement('img');d.appendChild(im);
  var p=document.createElement('button');p.className='p';p.textContent='‹';p.setAttribute('aria-label','Previous');
  var n=document.createElement('button');n.className='n';n.textContent='›';n.setAttribute('aria-label','Next');
  var x=document.createElement('button');x.className='x';x.textContent='×';x.setAttribute('aria-label','Close');
  if(btns.length>1){d.appendChild(p);d.appendChild(n);} d.appendChild(x);
  function go(k){i=(k+btns.length)%btns.length;im.src=btns[i].dataset.full;im.alt='';}
  function shut(){d.remove();document.removeEventListener('keydown',key);from.focus();}
  function key(ev){if(ev.key==='Escape')shut();else if(ev.key==='ArrowRight')go(i+1);else if(ev.key==='ArrowLeft')go(i-1);}
  p.addEventListener('click',function(ev){ev.stopPropagation();go(i-1);});
  n.addEventListener('click',function(ev){ev.stopPropagation();go(i+1);});
  x.addEventListener('click',shut); d.addEventListener('click',function(ev){if(ev.target===d)shut();});
  document.addEventListener('keydown',key); go(i); document.body.appendChild(d); x.focus();}
})();
"""

SERIES_JS = r"""
(function(){
 var D=window.SDATA, grid=document.getElementById('vids'); if(!D||!grid) return;
 var cards={}; grid.querySelectorAll('a.card[data-id]').forEach(function(a){cards[a.dataset.id]=a;});
 var st={person:'',role:'',year:'',tag:'',sort:'order'};
 var sel={person:document.getElementById('f-person'),role:document.getElementById('f-role'),year:document.getElementById('f-year'),
  tag:document.getElementById('f-tag'),sort:document.getElementById('f-sort')};
 var countEl=document.getElementById('f-count'), clr=document.getElementById('f-clear');
 function match(v){
  if(st.year&&v.year!==st.year) return false;
  if(st.tag&&v.tags.indexOf(st.tag)<0) return false;
  if(st.person&&!v.people.some(function(p){return p[0]===st.person;})) return false;
  if(st.role&&!v.people.some(function(p){return p[2]===st.role&&(!st.person||p[0]===st.person);})) return false;
  return true;}
 function apply(){
  var n=0, list=D.vids.slice();
  if(st.sort==='newest') list.sort(function(a,b){return a.date<b.date?1:a.date>b.date?-1:b.i-a.i;});
  else if(st.sort==='oldest') list.sort(function(a,b){return a.date<b.date?-1:a.date>b.date?1:a.i-b.i;});
  else if(st.sort==='longest') list.sort(function(a,b){return b.dur-a.dur||a.i-b.i;});
  else if(st.sort==='title') list.sort(function(a,b){return a.title.localeCompare(b.title);});
  else list.sort(function(a,b){return a.i-b.i;});
  var frag=document.createDocumentFragment();
  list.forEach(function(v){var a=cards[v.id]; var ok=match(v); a.hidden=!ok; if(ok) n++; frag.appendChild(a);});
  grid.appendChild(frag);
  countEl.textContent=n+' of '+D.vids.length;
  Object.keys(sel).forEach(function(k){if(sel[k]) sel[k].value=st[k];});
  clr.hidden=!(st.person||st.role||st.year||st.tag);
  var h=new URLSearchParams();Object.keys(st).forEach(function(k){if(st[k]&&!(k==='sort'&&st[k]==='order')) h.set(k,st[k]);});
  history.replaceState(null,'',location.pathname+location.search+(h.toString()?'#'+h.toString():''));}
 Object.keys(sel).forEach(function(k){if(sel[k]) sel[k].addEventListener('change',function(){st[k]=sel[k].value;apply();});});
 clr.addEventListener('click',function(ev){ev.preventDefault();st={person:'',role:'',year:'',tag:'',sort:st.sort};apply();});
 var init=new URLSearchParams(location.hash.slice(1));
 Object.keys(st).forEach(function(k){var v=init.get(k); if(v&&sel[k]&&[].some.call(sel[k].options,function(o){return o.value===v;})) st[k]=v;});
 apply();
})();
"""

PERSON_JS = r"""
(function(){
 var btns=[].slice.call(document.querySelectorAll('.rolebtns button')), grid=document.getElementById('vids'); if(!btns.length||!grid) return;
 var count=document.getElementById('f-count');
 btns.forEach(function(b){b.addEventListener('click',function(){
  var on=b.getAttribute('aria-pressed')!=='true';
  btns.forEach(function(x){x.setAttribute('aria-pressed','false');}); if(on) b.setAttribute('aria-pressed','true');
  var role=on?b.dataset.role:'', n=0, all=grid.children.length;
  [].forEach.call(grid.children,function(a){var ok=!role||(a.dataset.roles||'').split('|').indexOf(role)>=0; a.hidden=!ok; if(ok) n++;});
  count.textContent=n+' of '+all;});});
})();
"""

PEOPLE_JS = r"""
(function(){
 var inp=document.getElementById('pfilter'), ul=document.getElementById('plist'); if(!inp||!ul) return;
 inp.addEventListener('input',function(){var q=inp.value.trim().toLowerCase();
  [].forEach.call(ul.children,function(li){li.hidden=q&&li.textContent.toLowerCase().indexOf(q)<0;});});
})();
"""

WATCH_JS = r"""
(function(){
 var v=document.getElementById('vid'); if(!v) return;
 var cfg=JSON.parse(document.getElementById('wcfg').textContent);
 var part=cfg.part, btns=[].slice.call(document.querySelectorAll('.parts button')), lastSent=0;
 function mark(){btns.forEach(function(b){b.setAttribute('aria-current',(+b.dataset.part===part)?'true':'false');});}
 function tracks(n){[].slice.call(v.querySelectorAll('track')).forEach(function(t){t.remove();});
  (cfg.subs[n-1]||[]).forEach(function(s,i){var t=document.createElement('track');t.kind='subtitles';t.label=s.label;t.src=s.src;
   if(s.lang) t.srclang=s.lang; if(i===0&&cfg.subsOn) t.default=true; v.appendChild(t);});}
 function load(n,at,play){part=n;mark();v.src='/stream/'+cfg.id+'/'+n;tracks(n);v.load();
  v.addEventListener('loadedmetadata',function once(){v.removeEventListener('loadedmetadata',once);
   if(at>1&&(!v.duration||at<v.duration-5)){v.currentTime=at;} if(play){v.play().catch(function(){});}});}
 function send(force){
  if(!v.duration||!isFinite(v.duration)) return;
  var now=Date.now(); if(!force&&now-lastSent<14000) return; lastSent=now;
  var body='part='+part+'&pos='+v.currentTime.toFixed(1)+'&dur='+v.duration.toFixed(1);
  fetch('/progress/'+cfg.id,{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/x-www-form-urlencoded'},body:body,keepalive:true}).catch(function(){});}
 v.addEventListener('timeupdate',function(){if(!v.paused) send(false);});
 v.addEventListener('pause',function(){send(true);});
 v.addEventListener('ended',function(){send(true); if(part<cfg.parts){load(part+1,0,true);}});
 document.addEventListener('visibilitychange',function(){if(document.hidden) send(true);});
 btns.forEach(function(b){b.addEventListener('click',function(){send(true);load(+b.dataset.part,0,true);});});
 [].forEach.call(document.querySelectorAll('.chapters button'),function(b){b.addEventListener('click',function(){
  var p=+b.dataset.part, t=+b.dataset.t; if(p!==part){send(true);load(p,t,true);} else {v.currentTime=t; v.play().catch(function(){});}});});
 document.addEventListener('keydown',function(ev){
  var t=ev.target; if(t&&(t.tagName==='INPUT'||t.tagName==='TEXTAREA'||t.tagName==='SELECT'||(t.tagName==='BUTTON'&&ev.key===' '))) return;
  if(ev.key===' '||ev.key==='k'){ev.preventDefault(); if(v.paused) v.play().catch(function(){}); else v.pause();}
  else if(ev.key==='ArrowRight'){ev.preventDefault(); v.currentTime=Math.min((v.duration||1e9)-1,v.currentTime+10);}
  else if(ev.key==='ArrowLeft'){ev.preventDefault(); v.currentTime=Math.max(0,v.currentTime-10);}
  else if(ev.key==='f'){if(v.requestFullscreen) v.requestFullscreen();}});
 var box=document.getElementById('vstatus'), msg=document.getElementById('vmsg'), again=document.getElementById('vagain');
 var WAITS=[3,8,20], tries=0, lastT=cfg.pos||0, retryT=null, played=false;
 function say(t,end){box.hidden=false;msg.textContent=t;box.classList.toggle('end',!!end);}
 function head(n){return fetch('/stream/'+cfg.id+'/'+n,{method:'HEAD',credentials:'same-origin',cache:'no-store'}).then(function(r){return r.status;}).catch(function(){return 0;});}
 function why(st){if(st===503) return 'Too many people are watching right now.'; if(st===404||st===0) return 'This video can’t be reached right now.'; return 'The video stopped loading.';}
 function fail(){var at=v.currentTime>1?v.currentTime:lastT, code=v.error?v.error.code:0;
  head(part).then(function(st){
   if((st===200||st===206)&&(code===3||code===4)&&!played){say('This browser can’t show this video. Try another browser.',true);return;}
   if(tries>=WAITS.length){say(why(st)+' Try again in a few minutes.',true);return;}
   var w=WAITS[tries++]; say(why(st)+' Trying again…'); clearTimeout(retryT);
   retryT=setTimeout(function(){load(part,at,true);},w*1000);});}
 v.addEventListener('error',fail);
 v.addEventListener('playing',function(){played=true;tries=0;box.hidden=true;});
 v.addEventListener('timeupdate',function(){if(v.currentTime>0) lastT=v.currentTime;});
 again.addEventListener('click',function(){box.hidden=true;tries=0;load(part,lastT,true);});
 load(part,cfg.pos,cfg.autoplay);
})();
"""

FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#0e0e10"/>'
           '<path d="M24 18v28l22-14z" fill="#f5b942"/></svg>')


# ---------------------------------------------------------------- page parts
_req = threading.local()   # per request: owner, who, bid


def owner_ref() -> str:
    return "the owner" if S.owner_name.lower() == "owner" else S.owner_name


def menu_items():
    m = [("Home", "/"), ("Series", "/series"), ("People", "/people"), ("Years", "/years"), ("Collections", "/collections"),
         ("Requests", "/requests")]
    return m + ([("Owner", "/owner")] if getattr(_req, "owner", False) else [])


def layout(title: str, body: str, nav: str = "", q: str = "", logged_in: bool = True, script: str = "") -> str:
    t = e(title + " - " + S.title if title and title != S.title else S.title)
    top = ""
    if logged_in:
        who = getattr(_req, "who", "")
        links = "".join(f'<a href="{u}"{" class=on aria-current=page" if nav == n else ""}>{n}</a>' for n, u in menu_items())
        top = ('<header class="top"><div class="wrap"><a class="site" href="/">' + e(S.title) + '</a>'
               f'<nav class="menu" aria-label="Main">{links}</nav>'
               '<form class="searchbox" action="/search" method="get" role="search" autocomplete="off">'
               f'<input type="search" name="q" value="{e(q)}" placeholder="Search" aria-label="Search videos, series, people, tags" '
               'role="combobox" aria-autocomplete="list" aria-expanded="false" aria-controls="sugg">'
               '<ul class="sugg" id="sugg" role="listbox" hidden></ul></form>'
               f'<span class="who">{e(who)}<a href="/logout">Log out</a></span>'
               '<details class="mmenu"><summary>Menu</summary><div class="mpanel">'
               f'<form action="/search" method="get" role="search"><input type="search" name="q" value="{e(q)}" placeholder="Search" aria-label="Search"></form>'
               f'<nav aria-label="Main">{links}</nav>'
               f'<p class="mwho">{e(who)} · <a href="/logout">Log out</a></p></div></details></div></header>')
    js = ('<script>' + JS_COMMON + script + '</script>') if logged_in else ""
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex,nofollow"><meta name="color-scheme" content="dark">'
            '<link rel="icon" href="/favicon.svg" type="image/svg+xml">'
            f'<title>{t}</title><style>{CSS}</style></head><body>{top}<main class="wrap">{body}</main>{js}</body></html>')


def title_card(title, sub="", big=False) -> str:
    return (f'<div class="tc{" big" if big else ""}" style="background:{tint(title)}"><b>{e(title)}</b>'
            + (f'<span>{e(sub)}</span>' if sub else '') + '</div>')


def playable(v) -> bool:
    return v["play"] in ("direct", "ask")


def badges(v, picks) -> list:
    b = []
    if v["id"] in picks:
        b.append(f"{S.owner_name}'s pick")
    r = res_label(v["width"], v["height"])
    if r:
        b.append(r)
    rt = fmt_runtime(v["duration"])
    if rt:
        b.append(rt)
    if len(v["parts"]) > 1:
        b.append(f"{len(v['parts'])} parts")
    if any(v["subs"]):
        b.append("CC")
    if v["play"] == "no":
        b.append("Can't play here")
    return b


def card(cat, v, picks, href=None, frac=None, attrs="", line3=None) -> str:
    u = pic_url(v)
    pic = (f'<img src="{e(u)}" alt="" loading="lazy" decoding="async">' if u else title_card(v["title"], fmt_date(v["date"])))
    extra = ""
    if playable(v):
        extra += '<span class="play" aria-label="Plays here" title="Plays here">&#9654;</span>'
    if frac is not None:
        extra += f'<span class="prog"><i style="width:{max(2, min(100, int(frac * 100)))}%"></i></span>'
    bs = badges(v, picks)
    l2 = " · ".join(x for x in (cat.series_title(v), fmt_date(v["date"])) if x)
    l3 = line3 if line3 is not None else ", ".join(p["name"] for p in v["people"][:2]) or v["place"]
    return (f'<a class="card" href="{e(href or "/v/" + v["id"])}"{attrs}><div class="pic">{pic}'
            + ('<div class="badges">' + "".join(f'<span>{e(x)}</span>' for x in bs) + '</div>' if bs else '')
            + extra + f'</div><span class="t">{e(v["title"])}</span>'
            + (f'<span class="s">{e(l2)}</span>' if l2 else '') + (f'<span class="c">{e(l3)}</span>' if l3 else '') + '</a>')


def series_tile(cat, s) -> str:
    first = next((v for v in s["vids"] if pic_url(v)), None)
    u = (f"/poster/s/{s['slug']}" if s.get("poster") else "") or (pic_url(first) if first else "")
    pic = f'<img src="{e(u)}" alt="" loading="lazy" decoding="async">' if u else title_card(s["title"])
    return (f'<a class="card" href="/series/{e(s["slug"])}"><div class="pic">{pic}</div>'
            f'<span class="t">{e(s["title"])}</span><span class="s">{plural(len(s["vids"]), "video")}</span></a>')


def shelf(title, items, see_all="", sid="", sub="") -> str:
    return (f'<section class="shelf"{" id=" + chr(34) + e(sid) + chr(34) if sid else ""}><div class="head"><h2>{e(title)}</h2>'
            + (f'<p class="sub">{e(sub)}</p>' if sub else '')
            + (f'<a class="all" href="{e(see_all)}">See all</a>' if see_all else '') + '</div>'
            '<button class="arrow l" type="button" aria-label="Scroll left" hidden>&#8249;</button>'
            '<div class="row">' + "".join(items) + '</div>'
            '<button class="arrow r" type="button" aria-label="Scroll right">&#8250;</button></section>')


def request_box(cat, prefill="", msg="", matches=None) -> str:
    rows = "".join(f'<li><a href="{e(m["url"])}"><span class="n">{e(m["name"])}</span> &middot; {e(m["line"])}</a></li>'
                   for m in (matches or []))
    return ('<section class="wish" id="ask"><h2>Don&rsquo;t see what you&rsquo;re looking for?</h2>'
            f'<p>Tell {e(owner_ref())} what you&rsquo;d like to see.</p>'
            '<form method="post" action="/request">'
            f'<input type="text" name="text" maxlength="{REQUEST_MAX_CHARS}" value="{e(prefill)}" required '
            'placeholder="What you&rsquo;re looking for" aria-label="What you are looking for">'
            '<button class="primary">Send request</button></form>'
            f'<div class="wmatch" aria-live="polite"{"" if rows else " hidden"}><h3>Already here</h3><ul>{rows}</ul></div>'
            + (f'<p class="sent" role="status">{e(msg)}</p>' if msg else '') + '</section>')


def cant_play_html(v) -> str:
    who = getattr(_req, "who", "")
    if REQS.interested(who, v["id"]):
        act = f'<p class="sent">You told {e(owner_ref())} you&rsquo;re interested.</p>'
    else:
        act = (f'<form method="post" action="/interest/{v["id"]}"><button class="primary">I&rsquo;m interested</button></form>')
    return ('<div class="cantplay"><p>This video is in a format that doesn&rsquo;t play in web browsers. '
            f'Press I&rsquo;m interested to let {e(owner_ref())} know you&rsquo;d like to watch it.</p>' + act + '</div>')


def watch_button(v, label="Watch", extra="") -> str:
    return f'<a class="btn primary" href="/watch/{v["id"]}{extra}">&#9654; {e(label)}</a>'


def play_block(v, more="") -> str:
    """Watch button, or the can't-play note, or (for formats only some browsers play) both, settled by the browser."""
    if v["play"] == "direct":
        return f'<div class="actions">{watch_button(v)}{more}</div>'
    if v["play"] == "ask":
        return (f'<div class="needs" data-needs="{e(v["mime"])}"><div class="actions if-can">{watch_button(v)}{more}</div>'
                f'<div class="if-cant">{cant_play_html(v)}<div class="actions" style="margin-top:12px">{more}</div></div></div>')
    return cant_play_html(v) + (f'<div class="actions" style="margin-top:12px">{more}</div>' if more else '')


def pick_form(v, picks) -> str:
    if not getattr(_req, "owner", False):
        return ""
    on = v["id"] in picks
    return (f'<form class="pick" method="post" action="/pick/{v["id"]}"><input type="hidden" name="on" value="{"0" if on else "1"}">'
            f'<button aria-pressed="{"true" if on else "false"}">{"&#9733; Picked" if on else "&#9734; Pick"}</button></form>')


def meta_line(cat, v, with_series=True) -> str:
    return " · ".join(x for x in ((cat.series_title(v) if with_series else ""), fmt_date(v["date"]), v["place"],
                                  fmt_runtime(v["duration"]), res_label(v["width"], v["height"])) if x)


def featured(cat, picks):
    pv = [cat.by_id[i] for i in picks if i in cat.by_id]
    if pv:
        return pv[datetime.now().toordinal() % len(pv)]
    vids = sorted(cat.videos, key=lambda v: -v["added"])
    return next((v for v in vids if still_url(v) and playable(v)), None) or next((v for v in vids if pic_url(v)), None) \
        or (vids[0] if vids else None)


def recent(cat):
    return sorted(cat.videos, key=lambda v: (-v["added"], v["title"]))


# ---------------------------------------------------------------- pages
def page_home(cat, qs):
    picks = PICKS.ids()
    body = []
    if not cat.videos:
        body.append(f'<div class="phead"><h1>{e(S.title)}</h1><p>No videos yet.</p></div>')
        if getattr(_req, "owner", False):
            body.append(f'<p class="empty">Put video files in <code class="share">{e(S.media)}</code>, then run Rebuild index '
                        '(or <code class="share">python3 screening_room.py index --stills</code>).</p>')
        return layout(S.title, "".join(body), nav="Home")
    f = featured(cat, picks)
    if f:
        u = still_url(f, 1) or (f"/poster/v/{f['id']}" if f.get("poster") else "")
        art = f'<img class="art" src="{e(u)}" alt="">' if u else title_card(f["title"], fmt_date(f["date"]), big=True)
        acts = (watch_button(f) if f["play"] == "direct" else
                (f'<span class="needs" data-needs="{e(f["mime"])}"><span class="if-can">{watch_button(f)}</span></span>' if f["play"] == "ask" else ""))
        body.append('<section class="hero">' + art + '<div class="shade"></div><div class="over">'
                    f'<h1>{e(f["title"])}</h1><p class="meta">{e(meta_line(cat, f))}</p>'
                    f'<p class="people">{e(", ".join(p["name"] for p in f["people"][:3]))}</p>'
                    f'<div class="actions">{acts}<a class="btn" href="/v/{f["id"]}">Details</a></div></div></section>')
    bid = getattr(_req, "bid", "")
    cw = [(cat.by_id[i], p) for i, p in PROGRESS.mine(bid) if i in cat.by_id and playable(cat.by_id[i])] if bid else []
    if cw:
        body.append(shelf("Continue watching", [card(cat, v, picks, href=f"/watch/{v['id']}", frac=p["frac"]) for v, p in cw[:SHELF_MAX]],
                          "/shelf/continue" if len(cw) > SHELF_MAX else "", sid="continue"))
    pv = [cat.by_id[i] for i in picks if i in cat.by_id]
    if pv:
        body.append(shelf(f"{S.owner_name}'s picks", [card(cat, v, picks) for v in pv[:SHELF_MAX]], "/shelf/picks", sid="picks"))
    rec = recent(cat)
    body.append(shelf("Recently added", [card(cat, v, picks) for v in rec[:SHELF_MAX]], "/shelf/recent", sid="recent"))
    for c in COLLS.get(cat):
        if c["vids"]:
            body.append(shelf(c["title"], [card(cat, v, picks) for v in c["vids"][:SHELF_MAX]], f"/collection/{c['slug']}",
                              sid="c-" + c["slug"], sub=c["line"]))
    for s in cat.series.values():
        body.append(shelf(s["title"], [card(cat, v, picks) for v in s["vids"][:SHELF_MAX]], f"/series/{s['slug']}",
                          sid="s-" + s["slug"]))
    if cat.other:
        body.append(shelf("Other videos", [card(cat, v, picks) for v in cat.other[:SHELF_MAX]], "/shelf/other", sid="other"))
    body.append(request_box(cat))
    body.append('<div class="foot"></div>')
    return layout(S.title, "".join(body), nav="Home")


def grid(cat, vids, picks, attrs_fn=None) -> str:
    if not vids:
        return '<p class="empty">Nothing here yet.</p>'
    return ('<div class="grid" id="vids">' + "".join(card(cat, v, picks, attrs=attrs_fn(v) if attrs_fn else "") for v in vids)
            + '</div>')


def page_shelf(cat, key):
    picks = PICKS.ids()
    if key == "recent":
        title, vids = "Recently added", recent(cat)
    elif key == "picks":
        title, vids = f"{S.owner_name}'s picks", [cat.by_id[i] for i in picks if i in cat.by_id]
    elif key == "other":
        title, vids = "Other videos", cat.other
    elif key == "continue":
        bid = getattr(_req, "bid", "")
        title, vids = "Continue watching", [cat.by_id[i] for i, _ in PROGRESS.mine(bid) if i in cat.by_id]
    else:
        return None
    return layout(title, f'<div class="phead"><h1>{e(title)}</h1><p>{plural(len(vids), "video")}</p></div>'
                  + grid(cat, vids, picks) + '<div class="foot"></div>', nav="Home")


def page_series_list(cat):
    body = ['<div class="phead"><h1>Series</h1>'
            f'<p>{plural(len(cat.series), "series")}{", " + plural(len(cat.other), "other video") if cat.other else ""}</p></div>']
    tiles = [series_tile(cat, s) for s in cat.series.values()]
    if cat.other:
        first = next((v for v in cat.other if pic_url(v)), None)
        u = pic_url(first) if first else ""
        pic = f'<img src="{e(u)}" alt="" loading="lazy">' if u else title_card("Other videos")
        tiles.append(f'<a class="card" href="/shelf/other"><div class="pic">{pic}</div><span class="t">Other videos</span>'
                     f'<span class="s">{plural(len(cat.other), "video")}</span></a>')
    body.append('<div class="grid">' + "".join(tiles) + '</div>' if tiles else '<p class="empty">No series yet.</p>')
    return layout("Series", "".join(body) + '<div class="foot"></div>', nav="Series")


def page_series(cat, slug):
    s = cat.series.get(slug)
    if not s:
        return None
    picks = PICKS.ids()
    vids = s["vids"]
    people, roles, years, tags = {}, {}, {}, {}
    for v in vids:
        for p in v["people"]:
            k = slugify(p["name"])
            people.setdefault(k, [p["name"], set()])[1].add(v["id"])
            if p["role"]:
                roles.setdefault(p["role"], set()).add(v["id"])
        if v["year"]:
            years[v["year"]] = years.get(v["year"], 0) + 1
        for t in v["tags"]:
            tags.setdefault(slugify(t), [t, 0])[1] += 1
    body = [f'<div class="phead"><h1>{e(s["title"])}</h1><p>{plural(len(vids), "video")}'
            + (f' · {e(fmt_runtime(sum(v["duration"] for v in vids)))}' if any(v["duration"] for v in vids) else '') + '</p>'
            + (f'<p class="notes">{e(s["notes"])}</p>' if s.get("notes") else '') + '</div>']
    fb = ['<div class="filters" role="region" aria-label="Filters">']
    if people:
        fb.append('<select id="f-person" aria-label="Person"><option value="">Person</option>' + "".join(
            f'<option value="{e(k)}">{e(n)} ({len(ids)})</option>' for k, (n, ids) in sorted(people.items(), key=lambda x: (-len(x[1][1]), x[1][0]))) + '</select>')
    if roles:
        fb.append('<select id="f-role" aria-label="Role"><option value="">Role</option>' + "".join(
            f'<option value="{e(r)}">{e(r)} ({len(ids)})</option>' for r, ids in sorted(roles.items(), key=lambda x: (-len(x[1]), x[0]))) + '</select>')
    if len(years) > 1:
        fb.append('<select id="f-year" aria-label="Year"><option value="">Year</option>' + "".join(
            f'<option value="{y}">{y} ({n})</option>' for y, n in sorted(years.items(), reverse=True)) + '</select>')
    if tags:
        fb.append('<select id="f-tag" aria-label="Tag"><option value="">Tag</option>' + "".join(
            f'<option value="{e(k)}">{e(n)} ({c})</option>' for k, (n, c) in sorted(tags.items(), key=lambda x: (-x[1][1], x[1][0]))) + '</select>')
    fb.append('<select id="f-sort" aria-label="Sort"><option value="order">Series order</option><option value="newest">Newest first</option>'
              '<option value="oldest">Oldest first</option><option value="longest">Longest first</option><option value="title">Title A to Z</option></select>')
    fb.append(f'<span class="count" id="f-count" aria-live="polite">{len(vids)} of {len(vids)}</span>'
              '<a href="#" class="clear" id="f-clear" hidden>Clear</a></div>')
    body += fb
    body.append(grid(cat, vids, picks, lambda v: f' data-id="{v["id"]}"'))
    data = {"vids": [{"id": v["id"], "i": i, "year": v["year"], "date": v["date"] or "", "title": v["title"], "dur": v["duration"],
                      "tags": [slugify(t) for t in v["tags"]], "people": [[slugify(p["name"]), p["name"], p["role"]] for p in v["people"]]}
                     for i, v in enumerate(vids)]}
    body.append('<div class="foot"></div>')
    return layout(s["title"], "".join(body), nav="Series", script="window.SDATA=" + js_json(data) + ";" + SERIES_JS)


def page_video(cat, vid):
    v = cat.by_id.get(vid)
    if not v:
        return None
    picks = PICKS.ids()
    u = still_url(v, 1) or (f"/poster/v/{v['id']}" if v.get("poster") else "")
    art = f'<img class="art" src="{e(u)}" alt="">' if u else title_card(v["title"], fmt_date(v["date"]), big=True)
    body = [f'<section class="banner">{art}<div class="shade"></div></section><div class="rhead">'
            f'<h1>{e(v["title"])}</h1><p class="meta">{e(meta_line(cat, v))}'
            + (f' · <a href="/series/{e(v["series"])}" class="dim">All in this series</a>' if v["series"] else '') + '</p>'
            + play_block(v, pick_form(v, picks)) + '</div>']
    if v["id"] in picks:
        body.append(f'<p class="small" style="margin-top:14px">{e(S.owner_name)}&rsquo;s pick</p>')
    if len(v["parts"]) > 1:
        body.append(f'<p class="small" style="margin-top:14px">{plural(len(v["parts"]), "part")}, played one after another: '
                    + ", ".join(e(fmt_runtime(p["duration"]) or f"part {i}") for i, p in enumerate(v["parts"], 1)) + '</p>')
    n = STILLS.get(v["id"])["n"]
    if n > 1:
        body.append('<div class="strip">' + "".join(
            f'<button type="button" data-full="{e(still_url(v, i))}" aria-label="Still {i}"><img src="{e(still_url(v, i, True))}" alt="" loading="lazy"></button>'
            for i in range(1, n + 1)) + '</div>')
    if v["chapters"] and playable(v):
        body.append('<div class="section"><h2>Chapters</h2><div class="chapters">' + "".join(
            f'<a class="btn" href="/watch/{v["id"]}?part={c["part"]}&amp;t={int(c["t"])}">{e(c["title"])}'
            f'<span class="small">{chap_when(c, len(v["parts"]))}</span></a>'
            for c in v["chapters"]) + '</div></div>')
    if v["people"]:
        body.append('<div class="section"><h2>People</h2><div class="people">' + "".join(
            f'<a href="/people/{e(slugify(p["name"]))}"><span class="n">{e(p["name"])}</span>'
            + (f'<span class="r">{e(p["role"])}</span>' if p["role"] else '') + '</a>' for p in v["people"]) + '</div></div>')
    if v["tags"]:
        body.append('<div class="section"><h2>Tags</h2><div class="tags">' + "".join(
            f'<a href="/search?tag={e(slugify(t))}">{e(t)}</a>' for t in v["tags"]) + '</div></div>')
    if v["notes"]:
        body.append(f'<div class="section"><h2>Notes</h2><p class="notes">{e(v["notes"])}</p></div>')
    if v["series"]:
        s = cat.series[v["series"]]
        others = [x for x in s["vids"] if x is not v]
        if others:
            body.append(shelf(f"More from {s['title']}", [card(cat, x, picks) for x in others[:SHELF_MAX]], f"/series/{s['slug']}"))
    body.append('<div class="foot"></div>')
    return layout(v["title"], "".join(body), nav="Series" if v["series"] else "Home")


def page_watch(cat, vid, qs):
    v = cat.by_id.get(vid)
    if not v or not playable(v):
        return None
    n = len(v["parts"])
    bid = getattr(_req, "bid", "")
    pr = PROGRESS.get(bid, vid) if bid else {}
    part, pos = int(pr.get("part") or 1), float(pr.get("pos") or 0)
    if not (1 <= part <= n) or float(pr.get("frac") or 0) > 0.95:
        part, pos = 1, 0.0
    resumed = pos > 5
    autoplay = False
    if "t" in qs:
        try:
            part = min(max(1, int(qs.get("part", ["1"])[0])), n)
            pos = max(0.0, float(qs["t"][0]))
            resumed, autoplay = False, True
        except ValueError:
            pass
    poster = still_url(v, 1) or (f"/poster/v/{v['id']}" if v.get("poster") else "")
    subs = [[{"src": f"/subs/{vid}/{i}/{k}.vtt", "label": s["label"], "lang": s["lang"]} for k, s in enumerate(sl, 1)]
            for i, sl in enumerate(v["subs"], 1)]
    wcfg = {"id": vid, "parts": n, "part": part, "pos": pos, "subs": subs, "subsOn": False, "autoplay": autoplay}
    body = ['<div class="player">'
            + (f'<div class="needs" data-needs="{e(v["mime"])}"><div class="if-cant" style="margin-bottom:14px">{cant_play_html(v)}</div></div>'
               if v["play"] == "ask" else '')
            + f'<video id="vid" controls playsinline preload="metadata"{" poster=" + chr(34) + e(poster) + chr(34) if poster else ""}></video>'
            '<div class="vstatus" id="vstatus" role="status" aria-live="polite" hidden><span id="vmsg"></span>'
            '<button type="button" id="vagain">Try again</button></div>'
            f'<script type="application/json" id="wcfg">{js_json(wcfg)}</script>'
            f'<div class="under"><h1><a href="/v/{vid}">{e(v["title"])}</a></h1><p class="meta">{e(meta_line(cat, v))}</p>']
    if n > 1:
        body.append('<div class="parts">' + "".join(
            f'<button type="button" data-part="{i}" aria-current="{"true" if i == part else "false"}">Part {i}</button>'
            for i in range(1, n + 1)) + '</div>')
    if v["chapters"]:
        body.append('<div class="chapters"><span class="lab">Skip to</span>' + "".join(
            f'<button type="button" data-part="{c["part"]}" data-t="{c["t"]}">{e(c["title"])}<span class="ct">'
            f'{(str(c["part"]) + "/" if n > 1 else "") + clock(c["t"])}</span></button>' for c in v["chapters"]) + '</div>')
    if resumed:
        body.append(f'<p class="small" style="margin-top:12px">Picking up where you left off'
                    f'{" in part " + str(part) if n > 1 else ""} ({clock(pos)}).</p>')
    if any(v["subs"]):
        body.append('<p class="small" style="margin-top:12px">Subtitles: use the CC button in the player.</p>')
    body.append(f'<p class="small" style="margin-top:14px"><a class="dim" href="/v/{vid}">Video page</a>'
                + (f' · <a class="dim" href="/series/{e(v["series"])}">All of {e(cat.series_title(v))}</a>' if v["series"] else '')
                + ' · Keys: space play/pause, arrows skip 10 s, f full screen</p></div></div>')
    return layout(f'Watch {v["title"]}', "".join(body), nav="Series" if v["series"] else "Home", script=WATCH_JS)


def page_people(cat):
    ppl = sorted(cat.people.values(), key=lambda p: (p["name"].split()[-1].lower() if p["name"].split() else "", p["name"].lower()))
    body = [f'<div class="phead"><h1>People</h1><p>{plural(len(ppl), "person")}</p></div>']
    if not ppl:
        body.append('<p class="empty">No people yet. Add them in info.json files next to your videos (see the README).</p>')
    else:
        body.append('<input type="search" id="pfilter" placeholder="Filter names" aria-label="Filter names" style="margin-top:14px;max-width:420px;width:100%">'
                    '<ul class="names" id="plist">' + "".join(
                        f'<li><a href="/people/{e(p["key"])}">{e(p["name"])}</a><span class="k">{len(p["vids"])}'
                        + (f' · {e(", ".join(sorted(p["roles"], key=lambda r: -p["roles"][r])[:2]))}' if p["roles"] else '')
                        + '</span></li>' for p in ppl) + '</ul>')
    return layout("People", "".join(body) + '<div class="foot"></div>', nav="People", script=PEOPLE_JS)


def page_person(cat, key):
    p = cat.people.get(key)
    if not p:
        return None
    picks = PICKS.ids()
    vids = sorted(p["vids"], key=lambda v: (v["date"] or "9999", v["title"]))
    body = [f'<div class="phead"><h1>{e(p["name"])}</h1><p>{plural(len(vids), "video")}</p></div>']
    if len(p["roles"]) > 1 or (p["roles"] and sum(p["roles"].values()) < len(vids)):
        body.append('<div class="rolebtns" role="group" aria-label="Role">' + "".join(
            f'<button type="button" data-role="{e(r)}" aria-pressed="false">{e(r)} ({c})</button>'
            for r, c in sorted(p["roles"].items(), key=lambda x: -x[1])) + '</div>')
    body.append(f'<p class="small" style="margin-top:10px"><span id="f-count">{len(vids)} of {len(vids)}</span></p>')
    body.append('<div class="grid" id="vids">' + "".join(
        card(cat, v, picks, attrs=f' data-roles="{e("|".join(cat.roles_of(v, key)))}"',
             line3=", ".join(cat.roles_of(v, key)) or None) for v in vids) + '</div>')
    return layout(p["name"], "".join(body) + '<div class="foot"></div>', nav="People", script=PERSON_JS)


def page_years(cat):
    body = ['<div class="phead"><h1>Years</h1></div>']
    if not cat.years:
        body.append('<p class="empty">No dates yet. Dates come from file names like 2024-05-01 Title.mp4 or from info.json.</p>')
    else:
        body.append('<div class="yeargrid">' + "".join(
            f'<a href="/years/{y}"><b>{y}</b><span>{plural(len(vs), "video")}</span></a>'
            for y, vs in sorted(cat.years.items(), reverse=True)) + '</div>')
    undated = sum(1 for v in cat.videos if not v["year"])
    if undated and cat.years:
        body.append(f'<p class="small" style="margin-top:18px">{plural(undated, "video")} without a date.</p>')
    return layout("Years", "".join(body) + '<div class="foot"></div>', nav="Years")


def page_year(cat, y):
    vids = cat.years.get(y)
    if not vids:
        return None
    vids = sorted(vids, key=lambda v: (v["date"], v["title"]))
    return layout(y, f'<div class="phead"><h1>{e(y)}</h1><p>{plural(len(vids), "video")}</p></div>'
                  + grid(cat, vids, PICKS.ids()) + '<div class="foot"></div>', nav="Years")


def page_search(cat, qs):
    picks = PICKS.ids()
    tag = qs.get("tag", [""])[0]
    if tag:
        t = cat.tags.get(slugify(tag))
        vids = t["vids"] if t else []
        title = f"Tag: {t['name']}" if t else "Tag"
        return layout(title, f'<div class="phead"><h1>{e(title)}</h1><p>{plural(len(vids), "video")}</p></div>'
                      + grid(cat, vids, picks) + '<div class="foot"></div>', nav="")
    q = qs.get("q", [""])[0].strip()[:100]
    vids, series, people = search(cat, q) if q else ([], [], [])
    body = [f'<div class="phead"><h1>{"Search" if not q else "Results for " + chr(8220) + e(q) + chr(8221)}</h1>'
            + (f'<p>{plural(len(vids), "video")}, {plural(len(series), "series")}, {plural(len(people), "person")}</p>' if q else '')
            + '</div>']
    if not q:
        body.append('<form action="/search" method="get" style="margin-top:16px"><input type="search" name="q" placeholder="Search" '
                    'aria-label="Search" style="max-width:520px;width:100%"></form>')
    if series:
        body.append(shelf("Series", [series_tile(cat, s) for s in series]))
    if people:
        body.append('<div class="section"><h2>People</h2><div class="people">' + "".join(
            f'<a href="/people/{e(p["key"])}"><span class="n">{e(p["name"])}</span><span class="r">{plural(len(p["vids"]), "video")}</span></a>'
            for p in people[:24]) + '</div></div>')
    if vids:
        body.append('<div class="section"><h2>Videos</h2>' + grid(cat, vids, picks) + '</div>')
    if q and not (vids or series or people):
        body.append('<p class="empty">Nothing matches that.</p>')
    if q and len(vids) <= 3:
        body.append(request_box(cat, prefill=q, matches=find_matches(cat, q)))
    return layout("Search", "".join(body) + '<div class="foot"></div>', q=q)


def page_collections(cat):
    cs = COLLS.get(cat)
    body = [f'<div class="phead"><h1>Collections</h1><p>{plural(len(cs), "collection")}</p></div>']
    if not cs:
        body.append('<p class="empty">No collections yet.</p>')
    else:
        tiles = []
        for c in cs:
            first = next((v for v in c["vids"] if pic_url(v)), None)
            u = pic_url(first) if first else ""
            pic = f'<img src="{e(u)}" alt="" loading="lazy">' if u else title_card(c["title"])
            tiles.append(f'<a class="card" href="/collection/{e(c["slug"])}"><div class="pic">{pic}</div>'
                         f'<span class="t">{e(c["title"])}</span><span class="s">{plural(len(c["vids"]), "video")}</span>'
                         + (f'<span class="c">{e(c["line"])}</span>' if c["line"] else '') + '</a>')
        body.append('<div class="grid">' + "".join(tiles) + '</div>')
    return layout("Collections", "".join(body) + '<div class="foot"></div>', nav="Collections")


def page_collection(cat, slug):
    c = next((c for c in COLLS.get(cat) if c["slug"] == slug), None)
    if not c:
        return None
    return layout(c["title"], f'<div class="phead"><h1>{e(c["title"])}</h1>'
                  + (f'<p>{e(c["line"])}</p>' if c["line"] else '') + f'<p>{plural(len(c["vids"]), "video")}</p></div>'
                  + grid(cat, c["vids"], PICKS.ids()) + '<div class="foot"></div>', nav="Collections")


REQ_MSG = {"added": "Sent. Thank you.", "duplicate": "You already asked for that one.",
           "limit": f"That's {REQUESTS_PER_DAY} requests today. Please try again tomorrow.", "empty": "Type what you're looking for first."}


def when(s) -> str:
    try:
        dt = datetime.fromisoformat(s)
        return f"{dt.day} {dt.strftime('%b %Y')}"
    except (ValueError, TypeError):
        return str(s or "")[:10]


def page_requests(cat, qs):
    msg = REQ_MSG.get(qs.get("m", [""])[0], "")
    text = qs.get("text", [""])[0][:REQUEST_MAX_CHARS]
    body = ['<div class="phead"><h1>Requests</h1></div>',
            request_box(cat, msg=msg, matches=find_matches(cat, text) if text else None)]
    rows = sorted(REQS.open_rows("request"), key=lambda r: r.get("at", ""), reverse=True)
    body.append('<div class="section"><h2>Asked so far</h2>')
    if rows:
        body.append('<ul class="asks">' + "".join(
            f'<li><span class="tx">{e(r.get("text", ""))}</span><span class="k">{e(r.get("who", ""))} · {e(when(r.get("at")))}</span></li>'
            for r in rows[:200]) + '</ul>')
    else:
        body.append('<p class="empty">No requests yet.</p>')
    body.append('</div><div class="foot"></div>')
    return layout("Requests", "".join(body), nav="Requests")


def page_owner(cat, host):
    rows = REQS.all()
    reqs = sorted((r for r in rows if r.get("kind") == "request" and r.get("status") == "open"), key=lambda r: r.get("at", ""), reverse=True)
    ints = sorted((r for r in rows if r.get("kind") == "interest" and r.get("status") == "open"), key=lambda r: r.get("at", ""), reverse=True)

    def rm(r):
        return (f'<form method="post" action="/owner/remove"><input type="hidden" name="id" value="{e(r.get("id", ""))}">'
                '<button>Remove</button></form>')

    body = ['<div class="phead"><h1>Owner</h1><p>Only you see this page.</p></div>']
    body.append('<div class="section"><h2>Sharing</h2>'
                f'<p>Address: <code class="share">http://{e(host)}/</code></p>'
                f'<p>Friends&rsquo; password: <code class="share">{e(friend_pw())}</code></p>'
                '<p class="small">To change it, write a new password into friend_password.txt. Everyone has to log in again.</p></div>')
    body.append(f'<div class="section"><h2>Requests ({len(reqs)})</h2>')
    body.append('<table class="act"><tr><th>When</th><th>Who</th><th>Request</th><th>Already here</th><th></th></tr>' + "".join(
        f'<tr><td>{e(when(r.get("at")))}</td><td>{e(r.get("who", ""))}</td><td>{e(r.get("text", ""))}</td>'
        f'<td>{e(", ".join(r.get("matches") or []))}</td><td>{rm(r)}</td></tr>' for r in reqs) + '</table>' if reqs
                else '<p class="empty">No open requests.</p>')
    body.append(f'</div><div class="section"><h2>Interested in a format that doesn&rsquo;t play here ({len(ints)})</h2>')
    body.append('<table class="act"><tr><th>When</th><th>Who</th><th>Video</th><th>Format</th><th></th></tr>' + "".join(
        f'<tr><td>{e(when(r.get("at")))}</td><td>{e(r.get("who", ""))}</td><td><a href="/v/{e(r.get("video", ""))}">{e(r.get("title", ""))}</a></td>'
        f'<td>{e(r.get("format", ""))}</td><td>{rm(r)}</td></tr>' for r in ints) + '</table>' if ints
                else '<p class="empty">Nobody yet.</p>')
    with _streams_lock:
        open_now = _streams["n"]
    body.append(f'</div><div class="section"><h2>Library</h2><p class="dim">{plural(len(cat.videos), "video")} in '
                f'{plural(len(cat.series), "series")}. Index built {e(cat.built.replace("T", " ") or "never")}. '
                f'Streams open now: {open_now} of {S.max_streams}. ffmpeg {"found" if S.ffmpeg else "not found"}, '
                f'ffprobe {"found" if S.ffprobe else "not found"}.</p>'
                f'<p class="small">Media folder: <code class="share">{e(S.media)}</code></p></div><div class="foot"></div>')
    return layout("Owner", "".join(body), nav="Owner")


def page_login(err="", name="", nxt="/"):
    body = ('<div class="login"><h1>' + e(S.title) + '</h1>' + (f'<p class="err">{e(err)}</p>' if err else '')
            + '<form method="post" action="/login">'
            f'<input type="hidden" name="next" value="{e(nxt)}">'
            f'<label for="name">Your name</label><input id="name" name="name" type="text" value="{e(name)}" maxlength="40" autocomplete="name" required>'
            '<label for="password">Password</label><input id="password" name="password" type="password" autocomplete="current-password" required>'
            '<button class="primary">Log in</button></form></div>')
    return layout("Log in", body, logged_in=False)


def safe_next(n: str) -> str:
    return n if n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"


# ---------------------------------------------------------------- server
GZIP_TYPES = {"text/html", "application/json", "text/vtt", "image/svg+xml"}
_streams = {"n": 0}
_streams_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version = "ScreeningRoom"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def cookie(self, name: str) -> str:
        c = cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            return ""
        return c[name].value if name in c else ""

    def authed(self) -> bool:
        t = self.cookie("sr_auth")
        return bool(t) and hmac.compare_digest(t, friend_token())

    def is_owner(self) -> bool:
        t = self.cookie("sr_owner")
        return self.authed() and bool(t) and hmac.compare_digest(t, owner_token())

    def who(self) -> str:
        if self.is_owner():
            return S.owner_name
        return urllib.parse.unquote(self.cookie("sr_who"))[:40]

    def cookie_attr(self, max_age: int) -> str:
        return f"Max-Age={max_age}; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if S.cookie_secure else "")

    def send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        b = body.encode("utf-8") if isinstance(body, str) else body
        headers = list(headers or [])
        base = ctype.split(";")[0].strip()
        zippable = base in GZIP_TYPES
        if zippable and code == 200 and len(b) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "").lower():
            b = gzip.compress(b, 6)
            headers.append(("Content-Encoding", "gzip"))
        if zippable:
            headers.append(("Vary", "Accept-Encoding"))
        if getattr(self, "_new_bid", ""):
            headers.append(("Set-Cookie", f"sr_b={self._new_bid}; " + self.cookie_attr(31536000)))
            self._new_bid = ""
        self._status = code
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            if base == "text/html" and not any(k.lower() == "cache-control" for k, _ in headers):
                self.send_header("Cache-Control", "private, no-cache")
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as ex:
            self.close_connection = True
            log.info("viewer left before the reply was sent: %s %s (%s)", self.command, urllib.parse.urlsplit(self.path).path,
                     type(ex).__name__)

    def redirect(self, to, headers=None, code=302):
        self.send(code, "", "text/plain", [("Location", to)] + (headers or []))

    def to_login(self):
        self.redirect("/login?next=" + urllib.parse.quote(safe_next(self.path), safe=""))

    def not_found(self):
        if self.authed():
            return self.send(404, layout("Not found", '<div class="phead"><h1>Not found</h1></div><p class="empty"><a href="/">Home</a></p>'))
        return self.send(404, "Not found", "text/plain; charset=utf-8")

    def logline(self, t0):
        u = urllib.parse.urlsplit(self.path)
        q = re.sub(r"(?i)(^|&)(key|password)=[^&]*", r"\1\2=REDACTED", u.query)
        log.info("%s %s%s who=%r status=%s ms=%d ip=%s", self.command, u.path, ("?" + q) if q else "",
                 getattr(_req, "who", "") or "-", getattr(self, "_status", "-"), (time.time() - t0) * 1000, self.client_address[0])

    def setup_req(self):
        _req.owner = self.is_owner()
        _req.who = self.who()
        bid = self.cookie("sr_b")
        if not re.fullmatch(r"[0-9a-f]{24}", bid or ""):
            bid = secrets.token_hex(12)
            self._new_bid = bid
        _req.bid = bid

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        t0 = time.time()
        _req.who, _req.owner, _req.bid = "", False, ""
        try:
            self.route_get()
        except Exception:
            log.exception("error on GET %s", urllib.parse.urlsplit(self.path).path)
            try:
                self.send(500, "<!doctype html><meta name=robots content=noindex,nofollow><h1>Something went wrong</h1><p>The error is in the log.</p>")
            except Exception:
                pass
        finally:
            self.logline(t0)

    def route_get(self):
        cat = HOLD.get()
        u = urllib.parse.urlsplit(self.path)
        path, qs = u.path, urllib.parse.parse_qs(u.query)
        if path == "/robots.txt":
            return self.send(200, "User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
        if path == "/favicon.svg":
            return self.send(200, FAVICON, "image/svg+xml", [("Cache-Control", "public, max-age=604800")])
        if path == "/favicon.ico":
            return self.redirect("/favicon.svg", code=301)
        if path == "/login":
            return self.get_login(qs)
        if path == "/logout":
            return self.redirect("/login", [("Set-Cookie", "sr_auth=; " + self.cookie_attr(0)),
                                            ("Set-Cookie", "sr_owner=; " + self.cookie_attr(0))])
        if not self.authed():
            return self.to_login()
        self.setup_req()
        m = re.fullmatch(r"/stream/([0-9a-f]{10})/(\d{1,3})", path)
        if m:
            return self.stream(cat, m.group(1), int(m.group(2)))
        m = re.fullmatch(r"/subs/([0-9a-f]{10})/(\d{1,3})/(\d{1,2})\.vtt", path)
        if m:
            return self.subs(cat, m.group(1), int(m.group(2)), int(m.group(3)))
        m = re.fullmatch(r"/chapters/([0-9a-f]{10})\.json", path)
        if m:
            v = cat.by_id.get(m.group(1))
            if not v:
                return self.not_found()
            return self.send(200, json.dumps(v["chapters"]), "application/json; charset=utf-8")
        m = re.fullmatch(r"/still/([0-9a-f]{10})/(t?[1-4])\.jpg", path)
        if m:
            p = inside(S.stills, f"{m.group(1)}/{m.group(2)}.jpg")
            if not p or not p.is_file():
                return self.not_found()
            return self.send(200, p.read_bytes(), "image/jpeg", [("Cache-Control", "private, max-age=86400")])
        m = re.fullmatch(r"/poster/(v|s)/([a-z0-9-]{1,80})", path)
        if m:
            obj = cat.by_id.get(m.group(2)) if m.group(1) == "v" else cat.series.get(m.group(2))
            rel = (obj or {}).get("poster") or ""
            p = inside(S.media, rel) if rel else None
            if not p or not p.is_file() or p.suffix.lower() not in IMG_TYPES or p.stat().st_size > 20_000_000:
                return self.not_found()
            return self.send(200, p.read_bytes(), IMG_TYPES[p.suffix.lower()], [("Cache-Control", "private, max-age=86400")])
        if path == "/suggest":
            return self.send(200, json.dumps(suggest(cat, qs.get("q", [""])[0])), "application/json; charset=utf-8")
        if path == "/match":
            return self.send(200, json.dumps(find_matches(cat, qs.get("q", [""])[0][:REQUEST_MAX_CHARS])), "application/json; charset=utf-8")
        out = None
        if path == "/":
            out = page_home(cat, qs)
        elif (m := re.fullmatch(r"/shelf/([a-z]{1,20})", path)):
            out = page_shelf(cat, m.group(1))
        elif path == "/series":
            out = page_series_list(cat)
        elif (m := re.fullmatch(r"/series/([a-z0-9-]{1,90})", path)):
            out = page_series(cat, m.group(1))
        elif (m := re.fullmatch(r"/v/([0-9a-f]{10})", path)):
            out = page_video(cat, m.group(1))
        elif (m := re.fullmatch(r"/watch/([0-9a-f]{10})", path)):
            v = cat.by_id.get(m.group(1))
            if v and not playable(v):
                return self.redirect(f"/v/{v['id']}")
            out = page_watch(cat, m.group(1), qs)
        elif path == "/people":
            out = page_people(cat)
        elif (m := re.fullmatch(r"/people/([a-z0-9-]{1,90})", path)):
            out = page_person(cat, m.group(1))
        elif path == "/years":
            out = page_years(cat)
        elif (m := re.fullmatch(r"/years/(\d{4})", path)):
            out = page_year(cat, m.group(1))
        elif path == "/search":
            out = page_search(cat, qs)
        elif path == "/collections":
            out = page_collections(cat)
        elif (m := re.fullmatch(r"/collection/([a-z0-9-]{1,90})", path)):
            out = page_collection(cat, m.group(1))
        elif path == "/requests":
            out = page_requests(cat, qs)
        elif path == "/owner" and _req.owner:
            out = page_owner(cat, self.headers.get("Host", f"{S.host}:{S.port}"))
        if out is None:
            return self.not_found()
        return self.send(200, out)

    def get_login(self, qs):
        nxt = safe_next(qs.get("next", ["/"])[0])
        key = qs.get("key", [""])[0]
        ip = self.client_address[0]
        if key:
            wait = login_wait(ip)
            if wait:
                return self.send(429, page_login(f"Too many wrong tries. Please wait about {max(1, (wait + 59) // 60)} minutes.", "", nxt))
            if owner_key() and hmac.compare_digest(key.encode(), owner_key().encode()):
                bid = self.cookie("sr_b")
                hs = [("Set-Cookie", f"sr_auth={friend_token()}; " + self.cookie_attr(31536000)),
                      ("Set-Cookie", f"sr_owner={owner_token()}; " + self.cookie_attr(31536000)),
                      ("Set-Cookie", f"sr_who={urllib.parse.quote(S.owner_name)}; " + self.cookie_attr(31536000))]
                if not re.fullmatch(r"[0-9a-f]{24}", bid or ""):
                    hs.append(("Set-Cookie", f"sr_b={secrets.token_hex(12)}; " + self.cookie_attr(31536000)))
                log.info("owner key login from %s", ip)
                return self.redirect(nxt, hs)
            login_failed(ip)
            log.warning("wrong owner key from %s", ip)
            return self.send(403, page_login("That login link doesn't work.", "", nxt))
        if self.authed():
            return self.redirect(nxt)
        return self.send(200, page_login("", urllib.parse.unquote(self.cookie("sr_who"))[:40], nxt))

    # --- files
    def stream(self, cat, vid, n):
        v = cat.by_id.get(vid)
        if not v or not (1 <= n <= len(v["parts"])) or not playable(v):
            return self.not_found()
        part = v["parts"][n - 1]
        path = inside(S.media, part["rel"])
        if not path or not path.is_file():
            log.warning("stream: file missing or outside the media folder: id=%s part=%s", vid, n)
            return self.not_found()
        size = path.stat().st_size
        rng = self.headers.get("Range", "").strip()
        start, end, partial = 0, size - 1, False
        if rng:
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng)
            if not m or (not m.group(1) and not m.group(2)):
                return self.send(416, "", "text/plain", [("Content-Range", f"bytes */{size}")])
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start, end = max(0, size - int(m.group(2))), size - 1
            if start >= size or end < start:
                return self.send(416, "", "text/plain", [("Content-Range", f"bytes */{size}")])
            partial = True
        with _streams_lock:
            busy = _streams["n"] >= S.max_streams
            if not busy:
                _streams["n"] += 1
                now_open = _streams["n"]
        if busy:
            log.warning("stream BUSY: %d open; refused who=%r id=%s part=%s", S.max_streams, _req.who, vid, n)
            return self.send(503, layout("Busy", '<div class="phead"><h1>Too many people are watching right now</h1></div>'
                                         f'<p class="empty">Please try again in a few minutes. <a href="/v/{vid}">Back to the video</a></p>'),
                             headers=[("Retry-After", "60")])
        sent, t0 = 0, time.time()
        if self.command != "HEAD":
            log.info("stream start who=%r id=%s part=%s range=%d-%d of %d open=%d", _req.who, vid, n, start, end, size, now_open)
        try:
            f = open(path, "rb")
        except OSError:
            with _streams_lock:
                _streams["n"] -= 1
            return self.not_found()
        try:
            self._status = 206 if partial else 200
            self.send_response(self._status)
            self.send_header("Content-Type", VIDEO_TYPES.get(path.suffix.lower(), "application/octet-stream"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            self.send_header("X-Content-Type-Options", "nosniff")
            if getattr(self, "_new_bid", ""):
                self.send_header("Set-Cookie", f"sr_b={self._new_bid}; " + self.cookie_attr(31536000))
            self.end_headers()
            if self.command == "HEAD":
                return
            self.connection.settimeout(120)
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                sent += len(chunk)
                left -= len(chunk)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout, TimeoutError, OSError) as ex:
            self.close_connection = True
            log.info("stream closed by viewer id=%s part=%s after %d bytes (%s)", vid, n, sent, type(ex).__name__)
        finally:
            f.close()
            with _streams_lock:
                _streams["n"] -= 1
                left_open = _streams["n"]
            if self.command != "HEAD":
                log.info("stream end who=%r id=%s part=%s range=%d-%d sent=%d s=%.1f open=%d", _req.who, vid, n, start, end, sent,
                         time.time() - t0, left_open)

    def subs(self, cat, vid, n, k):
        v = cat.by_id.get(vid)
        if not v or not (1 <= n <= len(v["subs"])) or not (1 <= k <= len(v["subs"][n - 1])):
            return self.not_found()
        p = inside(S.media, v["subs"][n - 1][k - 1]["rel"])
        if not p or not p.is_file() or p.suffix.lower() not in SUB_EXT:
            return self.not_found()
        try:
            text = srt_to_vtt(read_text_any(p))
        except OSError:
            return self.not_found()
        log.info("subtitles served id=%s part=%s n=%s", vid, n, k)
        return self.send(200, text, "text/vtt; charset=utf-8", [("Cache-Control", "private, max-age=3600")])

    # --- POST
    def same_origin(self) -> bool:
        origin = self.headers.get("Origin", "")
        return not (origin and origin != "null" and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host", ""))

    def form(self) -> dict:
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 8000)
        except ValueError:
            n = 0
        raw = self.rfile.read(n).decode("utf-8", "replace") if n > 0 else ""
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

    def do_POST(self):
        t0 = time.time()
        _req.who, _req.owner, _req.bid = "", False, ""
        try:
            self.route_post()
        except Exception:
            log.exception("error on POST %s", urllib.parse.urlsplit(self.path).path)
            try:
                self.send(500, "Something went wrong. The error is in the log.", "text/plain; charset=utf-8")
            except Exception:
                pass
        finally:
            self.logline(t0)

    def route_post(self):
        cat = HOLD.get()
        path = urllib.parse.urlsplit(self.path).path
        f = self.form()
        if not self.same_origin():
            log.warning("POST %s refused: origin %r, host %r", path, self.headers.get("Origin"), self.headers.get("Host"))
            return self.send(403, "Wrong origin", "text/plain; charset=utf-8")
        if path == "/login":
            return self.post_login(f)
        if not self.authed():
            return self.send(403, "Log in first", "text/plain; charset=utf-8")
        self.setup_req()
        if path == "/request":
            text = " ".join(f.get("text", "").split())[:REQUEST_MAX_CHARS]
            if not text:
                return self.redirect("/requests?m=empty#ask", code=303)
            matches = find_matches(cat, text)
            res = REQS.add_request(_req.who or "-", text, matches)
            log.info("request: %s who=%r text=%r matches=%d", res.upper(), _req.who, text[:80], len(matches))
            return self.redirect("/requests?m=" + res + "&text=" + urllib.parse.quote(text) + "#ask", code=303)
        m = re.fullmatch(r"/interest/([0-9a-f]{10})", path)
        if m:
            v = cat.by_id.get(m.group(1))
            if not v or v["play"] == "direct":
                return self.not_found()
            res = REQS.add_interest(_req.who or "-", v)
            log.info("interest: %s who=%r id=%s", res.upper(), _req.who, v["id"])
            return self.redirect(f"/v/{v['id']}", code=303)
        m = re.fullmatch(r"/progress/([0-9a-f]{10})", path)
        if m:
            v = cat.by_id.get(m.group(1))
            try:
                part, pos, dur = int(f.get("part", "1")), float(f.get("pos", "0")), float(f.get("dur", "0"))
            except ValueError:
                return self.send(400, "Bad numbers", "text/plain; charset=utf-8")
            if not v or not (1 <= part <= len(v["parts"])) or pos < 0:
                return self.not_found()
            durs = [p["duration"] or (dur if i == part - 1 else 0) for i, p in enumerate(v["parts"])]
            total = sum(durs) or dur
            PROGRESS.save(_req.bid, v["id"], part, pos, dur, total, sum(durs[:part - 1]))
            return self.send(204, "", "text/plain")
        m = re.fullmatch(r"/pick/([0-9a-f]{10})", path)
        if m:
            if not _req.owner:
                log.warning("pick refused: not the owner (who=%r)", _req.who)
                return self.send(403, "Only the owner can do that", "text/plain; charset=utf-8")
            v = cat.by_id.get(m.group(1))
            if not v:
                return self.not_found()
            on = f.get("on") == "1"
            PICKS.toggle(v["id"], on)
            log.info("pick: %s id=%s %r", "ON" if on else "OFF", v["id"], v["title"])
            return self.redirect(f"/v/{v['id']}", code=303)
        if path == "/owner/remove":
            if not _req.owner:
                log.warning("remove refused: not the owner (who=%r)", _req.who)
                return self.send(403, "Only the owner can do that", "text/plain; charset=utf-8")
            ok = REQS.remove(f.get("id", ""))
            log.info("owner remove: id=%r %s", f.get("id", ""), "done" if ok else "not found")
            return self.redirect("/owner", code=303)
        return self.not_found()

    def post_login(self, f):
        ip = self.client_address[0]
        nxt = safe_next(f.get("next", "/"))
        name = " ".join(f.get("name", "").split())[:40]
        wait = login_wait(ip)
        if wait:
            return self.send(429, page_login(f"Too many wrong tries. Please wait about {max(1, (wait + 59) // 60)} minutes.", name, nxt))
        if not name:
            return self.send(200, page_login("Type your name.", name, nxt))
        if name.lower() == S.owner_name.lower():
            return self.send(200, page_login("Please use a different name.", "", nxt))
        if not hmac.compare_digest(f.get("password", "").strip().encode(), friend_pw().encode()):
            login_failed(ip)
            log.warning("wrong password from %s (name %r)", ip, name)
            return self.send(200, page_login("That password doesn't match.", name, nxt))
        hs = [("Set-Cookie", f"sr_auth={friend_token()}; " + self.cookie_attr(31536000)),
              ("Set-Cookie", f"sr_who={urllib.parse.quote(name)}; " + self.cookie_attr(31536000)),
              ("Set-Cookie", "sr_owner=; " + self.cookie_attr(0))]
        if not re.fullmatch(r"[0-9a-f]{24}", self.cookie("sr_b") or ""):
            hs.append(("Set-Cookie", f"sr_b={secrets.token_hex(12)}; " + self.cookie_attr(31536000)))
        log.info("login: %r from %s", name, ip)
        return self.redirect(nxt, hs, code=303)


def serve() -> None:
    first = not S.pw_file.exists()
    friend_pw()
    owner_key()
    secret()
    if not S.media.exists() and S.media.parent == S.config_path.parent:
        S.media.mkdir()
        print(f"Made an empty media folder: {S.media}")
    if not S.catalog.exists():
        threading.Thread(target=build_index, kwargs={"stills": False}, daemon=True).start()
    if first:
        print("Keep that password; it is shown only this once (it stays in friend_password.txt).")
    srv = ThreadingHTTPServer((S.host, S.port), Handler)
    srv.daemon_threads = True
    log.info("serving %s on http://%s:%d/ (media %s, ffmpeg %s, ffprobe %s, max streams %d)", S.title, S.host, S.port, S.media,
             "yes" if S.ffmpeg else "no", "yes" if S.ffprobe else "no", S.max_streams)
    print(f"{S.title} is running at http://{S.host}:{S.port}/")
    print(f"Owner login: http://{S.host}:{S.port}/login?key=<the key in owner_key.txt>")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("Stopped.")


def selfcheck() -> int:
    ok = bad = 0

    def check(name, got, want):
        nonlocal ok, bad
        if got == want:
            ok += 1
            print(f"PASS  {name}")
        else:
            bad += 1
            print(f"FAIL  {name}: got {got!r}, wanted {want!r}")

    root = S.media
    check("path inside the media folder is allowed", inside(root, "a/b.mp4") is not None, True)
    check("path with .. is refused", inside(root, "../config.json"), None)
    check("absolute path is refused", inside(root, "/etc/passwd"), None)
    check("nested .. is refused", inside(root, "a/../../x"), None)
    check("runtime 2h 12m", fmt_runtime(7920), "2h 12m")
    check("runtime 2h", fmt_runtime(7200), "2h")
    check("runtime 47m", fmt_runtime(47 * 60), "47m")
    check("runtime 35s", fmt_runtime(35), "35s")
    check("part 1 grouping", split_part("Day 3 Tide Pools part 1"), ("Day 3 Tide Pools", 1))
    check("-pt2 grouping", split_part("concert-pt2"), ("concert", 2))
    check("no part", split_part("Spring Concert 2023"), ("Spring Concert 2023", 0))
    check("date in name", clean_title("2024-03-14 Soil Basics"), ("Soil Basics", "2024-03-14"))
    check("resolution 1080p", res_label(1920, 1080), "1080p")
    check("vertical video labelled by the shorter side", res_label(1080, 1920), "1080p")
    check("letterboxed 1280x534 film is 720p", res_label(1280, 534), "720p")
    check("srt to vtt", srt_to_vtt("1\n00:00:01,500 --> 00:00:03,000\nHello\n"), "WEBVTT\n\n00:00:01.500 --> 00:00:03.000\nHello\n\n")
    check("chapter time 1:02:03", parse_time("1:02:03"), 3723.0)
    check("H.264 MP4 plays directly", play_mode(".mp4", {"vcodec": "h264", "acodec": "aac"})[0], "direct")
    check("HEVC MP4 is asked of the browser", play_mode(".mp4", {"vcodec": "hevc", "acodec": "aac"})[0], "ask")
    check("MKV doesn't play", play_mode(".mkv", {"vcodec": "h264", "acodec": "aac"})[0], "no")
    print(f"selfcheck: {ok} passed, {bad} failed")
    return 1 if bad else 0


def main() -> None:
    args = sys.argv[1:]
    cmd = args[0] if args else "serve"
    if cmd in ("-h", "--help", "help"):
        print(__doc__)
        return
    load_config(create=cmd in ("serve", "index"))
    if cmd == "serve":
        serve()
    elif cmd == "index":
        build_index(stills="--stills" in args)
    elif cmd == "owner-link":
        print(f"http://{S.host}:{S.port}/login?key={owner_key()}")
    elif cmd == "selfcheck":
        sys.exit(selfcheck())
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main()
