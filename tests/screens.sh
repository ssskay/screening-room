#!/bin/bash
# Headless Chrome screenshots of Screening Room at desktop and phone widths, against the demo films
# (tools/fetch_demo_films.py, then tools/make_demo_excerpts.py).
# Starts its own copy on a test port with a temporary data folder, logs in as a friend, stops the copy at the end.
# README pictures go to docs/ (screenshot-home, -series, -video, -phone); the rest to tests/screens/.
cd "$(dirname "$0")/.."
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PY=$(command -v python3)
PORT=${PORT:-5592}
B="http://127.0.0.1:$PORT"
LIB=${LIB:-$PWD/demo-films}
COLL=${COLL:-$PWD/collections.demo.json}
if [ -z "$CH" ]; then
  for c in "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" "$(command -v google-chrome)" "$(command -v chromium)"; do
    [ -x "$c" ] && CH="$c" && break; done
fi
[ -x "$CH" ] || { echo "Chrome not found"; exit 1; }
T=$(mktemp -d "${TMPDIR:-/tmp}/sr-screens.XXXXXX")
mkdir -p docs tests/screens
[ -d "$LIB" ] || { echo "$LIB is missing: run tools/fetch_demo_films.py and tools/make_demo_excerpts.py first"; exit 1; }
cat > $T/config.json <<EOF
{"site_title": "Screening Room", "media_folder": "$LIB", "data_folder": "$T/data", "collections_file": "$COLL",
 "host": "127.0.0.1", "port": $PORT, "max_streams": 6, "owner_name": "Owner"}
EOF
export SR_CONFIG=$T/config.json
"$PY" screening_room.py index --stills > $T/index.txt 2>&1 || { echo "index failed"; cat $T/index.txt; exit 1; }
"$PY" screening_room.py serve > $T/server.out 2>&1 &
SRV=$!
trap 'kill $SRV 2>/dev/null' EXIT
for i in $(seq 1 40); do curl -s -o /dev/null --max-time 1 "$B/robots.txt" && break; sleep 0.25; done
FPW=$(tr -d '\n' < $T/data/friend_password.txt); KEY=$(tr -d '\n' < $T/data/owner_key.txt)
id(){ "$PY" -c "
import json,sys
print([v['id'] for v in json.load(open('$T/data/catalog.json'))['videos'] if v['title']==sys.argv[1]][0])" "$1"; }
VW=$(id "Big Buck Bunny")
# a pick and one half-watched video, so the home page shows those shelves
curl -s -c $T/oj -b $T/oj -o /dev/null "$B/login?key=$KEY"
for t in "Elephants Dream" "Tears of Steel" "Big Buck Bunny"; do curl -s -b $T/oj -o /dev/null --data "on=1" "$B/pick/$(id "$t")"; done

# Each shot uses a fresh Chrome profile that logs in as a friend through a local form page, then opens the page.
loginpage(){ # file next-path
  "$PY" - "$1" "$B" "$FPW" "$2" <<'EOF'
import sys, html
out, base, pw, nxt = sys.argv[1:5]
open(out, "w").write(f'''<!doctype html><body style="background:#0e0e10"><form method="post" action="{base}/login">
<input name="name" value="Sam"><input name="password" value="{html.escape(pw)}"><input name="next" value="{html.escape(nxt)}"></form>
<script>document.forms[0].submit()</script>''')
EOF
}
# Phone width: Chrome's DevTools phone emulation (a headless window can't be made 390 px wide on a Mac)
phone(){ # out-file path [max-height]
  loginpage "$T/login-phone-$$.html" "$2"
  "$PY" tests/phone_shot.py "$CH" "file://$T/login-phone-$$.html" "$1" 390 844 ${3:-1800}
}
shot(){ # out-file path width height [budget]
  P=$(mktemp -d "$T/prof.XXXX")
  loginpage "$T/login-$$.html" "$2"
  "$CH" --headless=new --disable-gpu --no-first-run --no-default-browser-check --user-data-dir="$P" --hide-scrollbars \
    --autoplay-policy=no-user-gesture-required --virtual-time-budget=${5:-6000} --window-size=$3,$4 \
    --screenshot="$PWD/$1" "file://$T/login-$$.html" > /dev/null 2>&1
  echo "$1: $(wc -c < "$1" 2>/dev/null | tr -d ' ') bytes"
}
shot docs/screenshot-home.png / 1440 1500
shot docs/screenshot-series.png /series/blender-open-movies 1440 1100
shot docs/screenshot-video.png "/watch/$VW" 1440 1100 8000
phone docs/screenshot-phone.png / 1800
shot tests/screens/home-full.png / 1440 3600
shot tests/screens/video-page.png "/v/$(id 'Big Buck Bunny')" 1440 1700
shot tests/screens/two-parts.png "/watch/$(id 'Elephants Dream in two parts')" 1440 1100 8000
shot tests/screens/search.png "/search?q=bunny" 1440 1000
shot tests/screens/requests.png "/requests?text=sintel" 1440 1000
shot tests/screens/people.png /people 1440 900
shot tests/screens/person.png /people/ian-hubert 1440 900
shot tests/screens/collections.png /collections 1440 900
phone tests/screens/phone-video.png "/v/$(id 'Big Buck Bunny')" 1500
phone tests/screens/phone-series.png /series/excerpts 1500
P=$(mktemp -d "$T/prof.XXXX"); "$CH" --headless=new --disable-gpu --no-first-run --user-data-dir="$P" --hide-scrollbars \
  --virtual-time-budget=3000 --window-size=1440,800 --screenshot="$PWD/tests/screens/login.png" "$B/login" > /dev/null 2>&1
echo "tests/screens/login.png: $(wc -c < tests/screens/login.png | tr -d ' ') bytes"
# the series filters after the page's own JavaScript ran
P=$(mktemp -d "$T/prof.XXXX")
"$PY" - "$T/login-f.html" "$B" "$FPW" "/series/excerpts#person=sacha-goedegebure" <<'EOF'
import sys, html
out, base, pw, nxt = sys.argv[1:5]
open(out, "w").write(f'''<!doctype html><form method="post" action="{base}/login"><input name="name" value="Sam">
<input name="password" value="{html.escape(pw)}"><input name="next" value="{html.escape(nxt)}"></form><script>document.forms[0].submit()</script>''')
EOF
D=$("$CH" --headless=new --disable-gpu --no-first-run --user-data-dir="$P" --virtual-time-budget=4000 --dump-dom "file://$T/login-f.html" 2>/dev/null)
got=$(echo "$D" | grep -o 'id="f-count"[^>]*>[^<]*' | sed 's/.*>//')
[ "$got" = "3 of 8" ] && echo "PASS  series filter person=sacha-goedegebure: '$got'" || echo "FAIL  series filter person=sacha-goedegebure: '$got' (wanted '3 of 8')"
kill $SRV 2>/dev/null; wait $SRV 2>/dev/null
echo "test server (pid $SRV) stopped"
