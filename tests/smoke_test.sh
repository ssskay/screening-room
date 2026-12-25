#!/bin/bash
# Smoke test: starts Screening Room on a test port against the sample library with a temporary data folder,
# checks it with curl, then stops the copy it started (by its pid; nothing else).
# Usage: tests/smoke_test.sh            (makes sample-library/ first if it is missing)
# Results: tests/last_run.txt, plus a dated copy in audits/.
cd "$(dirname "$0")/.."
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PY=$(command -v python3)
PORT=${PORT:-5591}
B="http://127.0.0.1:$PORT"
LIB=${LIB:-$PWD/sample-library}
T=$(mktemp -d "${TMPDIR:-/tmp}/sr-smoke.XXXXXX")
OUT=tests/last_run.txt
J=$T/jar; JO=$T/owner_jar; H=$T/pages; mkdir -p $H audits
pass=0; fail=0
ok(){ echo "PASS  $*" >> $OUT; pass=$((pass+1)); }
bad(){ echo "FAIL  $*" >> $OUT; fail=$((fail+1)); }
echo "smoke test $(date '+%Y-%m-%d %H:%M:%S') against $B (library ${LIB#$PWD/}, data $T)" > $OUT

[ -d "$LIB" ] || "$PY" tools/make_sample_library.py "$LIB" > $T/make.log 2>&1
cat > $T/config.json <<EOF
{"site_title": "Screening Room", "media_folder": "$LIB", "data_folder": "$T/data", "collections_file": "$PWD/collections.example.json",
 "host": "127.0.0.1", "port": $PORT, "max_streams": 2, "owner_name": "Owner"}
EOF
export SR_CONFIG=$T/config.json
export PYTHONDONTWRITEBYTECODE=1   # no __pycache__ in the repo folder

"$PY" screening_room.py selfcheck > $T/selfcheck.txt 2>&1 && ok "selfcheck: $(tail -1 $T/selfcheck.txt)" || bad "selfcheck: $(grep FAIL $T/selfcheck.txt | head -3)"
"$PY" tools/captions.py selfcheck > $T/captions.txt 2>&1 && ok "captions $(tail -1 $T/captions.txt)" || bad "captions selfcheck: $(grep FAIL $T/captions.txt | head -3)"
"$PY" screening_room.py index --stills > $T/index.txt 2>&1 && ok "index --stills: $(grep '^index:' $T/index.txt)" || bad "index failed: $(tail -3 $T/index.txt)"
grep -q 'series' $T/index.txt && ! grep -q 'seriess' $T/index.txt && ok "index line spells the plural of series correctly" || bad "plural of series"
grep -q '^stills:' $T/index.txt && ok "$(grep '^stills:' $T/index.txt)" || bad "no stills line"

"$PY" screening_room.py serve > $T/server.out 2>&1 &
SRV=$!
echo $SRV > $T/server.pid
for i in $(seq 1 40); do curl -s -o /dev/null --max-time 1 "$B/robots.txt" && break; sleep 0.25; done
cleanup(){ kill $SRV 2>/dev/null; jobs -p | xargs kill 2>/dev/null; }
trap cleanup EXIT
FPW=$(tr -d '\n' < $T/data/friend_password.txt); KEY=$(tr -d '\n' < $T/data/owner_key.txt)
ids(){ "$PY" -c "
import json,sys
c=json.load(open('$T/data/catalog.json'))
v=[v for v in c['videos'] if v['title']==sys.argv[1]]
print(v[0]['id'] if v else 'none')" "$1"; }
V_DIRECT=$(ids "Seed Saving"); V_CHAP=$(ids "Pruning Fruit Trees"); V_MKV=$(ids "Composting Q&A"); V_HEVC=$(ids "Day 2 Lighthouse")
V_PARTS=$(ids "Day 3 Tide Pools"); V_LONG=$(ids "Backyard Telescope Night")
NV=$("$PY" -c "import json;print(len(json.load(open('$T/data/catalog.json'))['videos']))")
[ "$NV" -ge 12 ] && ok "catalog has $NV videos" || bad "catalog has $NV videos"

# ---- login required everywhere
for p in "/" "/series" "/series/garden-club-talks-2024" "/v/$V_DIRECT" "/watch/$V_DIRECT" "/people" "/years" "/search?q=soil" \
         "/collections" "/requests" "/owner" "/suggest?q=so" "/match?q=soil" "/stream/$V_DIRECT/1" "/subs/$V_DIRECT/1/1.vtt" \
         "/chapters/$V_CHAP.json" "/still/$V_DIRECT/1.jpg"; do
  r=$(curl -s -o /dev/null -w '%{http_code} %{redirect_url}' "$B$p")
  case "$r" in "302 $B/login"*) ok "logged out: $p -> login";; *) bad "logged out: $p -> $r";; esac
done
r=$(curl -s -w '%{http_code}' -o $H/robots "$B/robots.txt"); grep -q "Disallow: /" $H/robots && [ "$r" = 200 ] && ok "robots.txt disallows all" || bad "robots.txt $r"
r=$(curl -s -o /dev/null -w '%{http_code}' -X POST --data "text=hello" "$B/request"); [ "$r" = 403 ] && ok "POST /request logged out -> 403" || bad "POST /request logged out -> $r"

# ---- passwords
r=$(curl -s -c $J -b $J -o $H/wrong -w '%{http_code}' --data-urlencode "name=Smoke Tester" --data-urlencode "password=wrong-password" "$B/login")
grep -q "That password doesn" $H/wrong && ! grep -q sr_auth $J && ok "wrong password refused ($r, no auth cookie)" || bad "wrong password ($r)"
r=$(curl -s -o /dev/null -w '%{http_code}' "$B/login?key=not-the-key"); [ "$r" = 403 ] && ok "wrong owner key -> 403" || bad "wrong owner key -> $r"
r=$(curl -s -o $H/ownername -w '%{http_code}' --data-urlencode "name=Owner" --data-urlencode "password=$FPW" "$B/login")
grep -q "different name" $H/ownername && ok "friends can't log in as the owner's name" || bad "owner name login ($r)"
r=$(curl -s -c $J -b $J -o /dev/null -w '%{http_code} %{redirect_url}' --data-urlencode "name=Smoke Tester" --data-urlencode "password=$FPW" --data-urlencode "next=/" "$B/login")
grep -q sr_auth $J && ok "right password -> $r, auth cookie set" || bad "login -> $r"
grep -q "#HttpOnly_" $J && ok "cookies are HttpOnly" || bad "cookies not HttpOnly"
r=$(curl -s -c $JO -b $JO -o /dev/null -w '%{http_code}' "$B/login?key=$KEY&next=/owner"); grep -q sr_owner $JO && ok "owner key login -> $r, owner cookie set" || bad "owner login -> $r"

# ---- pages
page(){ # path expected-text
  f=$H/p$(echo "$1" | cksum | cut -d' ' -f1)
  r=$(curl -s --compressed -b $J -o $f -w '%{http_code} %{size_download}B %{time_total}s' "$B$1")
  if [ "${r%% *}" = 200 ] && grep -qF -- "$2" $f; then ok "page $1 -> $r, has '$2'"; else bad "page $1 -> $r, wanted '$2'"; fi
}
page "/" "Recently added"
page "/" "Garden Club Talks 2024"
page "/" "Don&rsquo;t see what you&rsquo;re looking for?"
page "/" "Talks and panels"
page "/series" "Family Trip to the Coast"
page "/series/garden-club-talks-2024" 'id="f-person"'
page "/series/garden-club-talks-2024" "Tobias Fennimore"
page "/v/$V_DIRECT" "Seed Saving"
page "/v/$V_DIRECT" "&#9654; Watch"
page "/v/$V_DIRECT" "Juniper Okafor"
page "/v/$V_PARTS" "2 parts"
page "/v/$V_MKV" "doesn&rsquo;t play in web browsers"
page "/v/$V_MKV" "I&rsquo;m interested"
page "/v/$V_HEVC" 'data-needs="video/mp4; codecs=&quot;hvc1'
page "/v/$V_LONG" "40s"
page "/watch/$V_DIRECT" '<video id="vid"'
page "/watch/$V_DIRECT" "/subs/$V_DIRECT/1/1.vtt"
page "/watch/$V_CHAP" "Skip to"
page "/watch/$V_PARTS" 'data-part="2"'
page "/people" "Elsie Marchetti"
page "/people/tobias-fennimore" "Panelist"
page "/years" "2024"
page "/years/2023" "Winter Concert"
page "/search?q=tide" "Day 3 Tide Pools"
page "/search?q=okafor" "Juniper Okafor"
page "/search?tag=gardening" "Soil Basics"
page "/collections" "Talks and panels"
page "/collection/talks-and-panels" "Composting Q&amp;A"
page "/requests" "Send request"
page "/suggest?q=gard" '"kind": "Series"'
page "/match?q=anything%20with%20tobias%20fennimore" "Tobias Fennimore"
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' "$B/watch/$V_MKV"); [ "$r" = 302 ] && ok "/watch of a file that can't play -> 302 to its page" || bad "/watch mkv -> $r"
for p in "/v/0000000000" "/series/nope" "/people/nope" "/years/1900" "/collection/nope"; do
  r=$(curl -s -b $J -o /dev/null -w '%{http_code}' "$B$p"); [ "$r" = 404 ] && ok "$p -> 404" || bad "$p -> $r"; done
g=$(curl -s -b $J -H 'Accept-Encoding: gzip' -o /dev/null -w '%{size_download}' "$B/"); u=$(curl -s -b $J -o /dev/null -w '%{size_download}' "$B/")
[ "$g" -lt "$u" ] && ok "home page gzipped: $u -> $g bytes" || bad "gzip: $u -> $g"
curl -s -b $J -D $H/hdr -o /dev/null "$B/"; grep -qi "x-robots-tag: noindex" $H/hdr && ok "pages send X-Robots-Tag noindex" || bad "no X-Robots-Tag"

# ---- streaming
F=$LIB/"Garden Club Talks 2024/2024-05-09 Seed Saving.mp4"
SIZE=$(wc -c < "$F" | tr -d ' ')
r=$(curl -s -b $J -r 1000-1999 -D $H/rh -o $H/range -w '%{http_code}' "$B/stream/$V_DIRECT/1")
want=$(dd if="$F" bs=1 skip=1000 count=1000 2>/dev/null | cksum); got=$(cksum < $H/range)
[ "$r" = 206 ] && [ "$want" = "$got" ] && grep -qi "content-range: bytes 1000-1999/$SIZE" $H/rh && ok "range 1000-1999 -> 206, same bytes as the file, Content-Range right" || bad "range -> $r ($got vs $want)"
r=$(curl -s -b $J -r -500 -o $H/tail -w '%{http_code} %{size_download}' "$B/stream/$V_DIRECT/1"); [ "$r" = "206 500" ] && ok "suffix range -500 -> $r" || bad "suffix range -> $r"
r=$(curl -s -b $J -o /dev/null -w '%{http_code} %{size_download}' "$B/stream/$V_DIRECT/1"); [ "$r" = "200 $SIZE" ] && ok "whole file -> $r" || bad "whole file -> $r (size $SIZE)"
r=$(curl -s -b $J -r "$SIZE-" -o /dev/null -w '%{http_code}' "$B/stream/$V_DIRECT/1"); [ "$r" = 416 ] && ok "range past the end -> 416" || bad "range past end -> $r"
r=$(curl -s -b $J -r 0-99 -o /dev/null -w '%{http_code}' "$B/stream/$V_PARTS/2"); [ "$r" = 206 ] && ok "part 2 of a two-part video streams" || bad "part 2 -> $r"
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' "$B/stream/$V_PARTS/3"); [ "$r" = 404 ] && ok "part 3 of a two-part video -> 404" || bad "part 3 -> $r"
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' "$B/stream/$V_MKV/1"); [ "$r" = 404 ] && ok "stream of a file that can't play -> 404" || bad "stream mkv -> $r"

# ---- path safety
for p in "/stream/../../config.json" "/still/../friend_password.txt" "/still/$V_DIRECT/../../owner_key.txt" "/poster/v/..%2F..%2Fconfig.json" \
         "/subs/$V_DIRECT/1/../../../../etc/passwd" "/stream/%2e%2e%2f%2e%2e%2fetc%2fpasswd/1" "/static/../screening_room.py" "/still/$V_DIRECT/5.jpg"; do
  r=$(curl -s --path-as-is -b $J -o $H/trav -w '%{http_code}' "$B$p")
  if { [ "$r" = 404 ] || [ "$r" = 403 ]; } && ! grep -q "$FPW\|$KEY" $H/trav; then ok "traversal $p -> $r"; else bad "traversal $p -> $r"; fi
done
"$PY" - "$LIB" <<'EOF' > $T/inside.txt
import sys; sys.argv=[sys.argv[0]]; import importlib.util, os
spec=importlib.util.spec_from_file_location("sr","screening_room.py"); sr=importlib.util.module_from_spec(spec); spec.loader.exec_module(sr)
from pathlib import Path
root=Path(os.environ.get("LIB_ROOT", "."))
print("ok" if sr.inside(root,"../../etc/passwd") is None and sr.inside(root,"/etc/passwd") is None else "LEAK")
EOF
grep -q '^ok$' $T/inside.txt && ok "a catalog entry pointing outside the media folder is refused by inside()" || bad "inside(): $(cat $T/inside.txt)"

# ---- subtitles and chapters
r=$(curl -s -b $J -o $H/vtt -w '%{http_code}' "$B/subs/$V_DIRECT/1/1.vtt")
[ "$r" = 200 ] && head -1 $H/vtt | grep -q WEBVTT && grep -q "00:00:01.000 --> 00:00:05.000" $H/vtt && ok "subtitles: .srt served as WebVTT" || bad "subtitles -> $r"
r=$(curl -s -b $J -o $H/chap -w '%{http_code}' "$B/chapters/$V_CHAP.json"); grep -q '"Where to cut"' $H/chap && ok "chapters.json served ($r)" || bad "chapters -> $r"
r=$(curl -s -b $J -o $H/still -w '%{http_code} %{content_type}' "$B/still/$V_DIRECT/t1.jpg"); [ "$r" = "200 image/jpeg" ] && ok "still thumbnail served" || bad "still -> $r"

# ---- requests and interest
touch $T/data/requests.jsonl; b0=$(wc -l < $T/data/requests.jsonl)
r=$(curl -s -b $J -o /dev/null -w '%{http_code} %{redirect_url}' --data-urlencode "text=The 2025 garden club talks please" "$B/request"); b1=$(wc -l < $T/data/requests.jsonl)
[ "${r%% *}" = 303 ] && [ $((b1-b0)) = 1 ] && ok "request saved -> $r, requests.jsonl +1" || bad "request -> $r, lines $b0 -> $b1"
grep -q '"matches": \["Garden Club Talks 2024"' $T/data/requests.jsonl && ok "request kept what was already here (Garden Club Talks 2024)" || bad "request matches: $(tail -1 $T/data/requests.jsonl)"
curl -s -b $J -o /dev/null --data-urlencode "text=The 2025 garden club talks please" "$B/request"; b2=$(wc -l < $T/data/requests.jsonl)
[ $b2 = $b1 ] && ok "same request again adds no line" || bad "duplicate request written"
curl -s -b $J "$B/requests" | grep -q "The 2025 garden club talks please" && ok "/requests lists it" || bad "/requests does not list it"
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' -X POST -H "Origin: http://evil.example" --data "text=x" "$B/request"); [ "$r" = 403 ] && ok "POST from another origin -> 403" || bad "cross-origin POST -> $r"
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' -X POST "$B/interest/$V_MKV"); grep -q "\"video\": \"$V_MKV\"" $T/data/requests.jsonl && ok "I'm interested saved ($r)" || bad "interest -> $r"
curl -s -b $J "$B/v/$V_MKV" | grep -q "you&rsquo;re interested" && ok "video page says the friend is interested" || bad "interest not shown"

# ---- owner-only
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' "$B/owner"); [ "$r" = 404 ] && ok "friend: /owner -> 404" || bad "friend /owner -> $r"
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' --data "on=1" "$B/pick/$V_DIRECT"); [ "$r" = 403 ] && ok "friend: pick -> 403" || bad "friend pick -> $r"
RID=$(head -1 $T/data/requests.jsonl | "$PY" -c "import json,sys;print(json.loads(sys.stdin.readline())['id'])")
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' --data "id=$RID" "$B/owner/remove"); [ "$r" = 403 ] && ok "friend: remove a request -> 403" || bad "friend remove -> $r"
curl -s -b $J "$B/v/$V_DIRECT" | grep -q 'action="/pick/' && bad "friend sees the pick button" || ok "friend doesn't see the pick button"
r=$(curl -s --compressed -b $JO -o $H/owner -w '%{http_code}' "$B/owner"); [ "$r" = 200 ] && grep -q "The 2025 garden club talks please" $H/owner && grep -q "$FPW" $H/owner && ok "owner: /owner lists the request and the friends' password" || bad "owner page -> $r"
grep -q "Composting Q&amp;A" $H/owner && ok "owner: /owner lists the interest" || bad "owner page has no interest"
r=$(curl -s -b $JO -o /dev/null -w '%{http_code}' --data "on=1" "$B/pick/$V_DIRECT"); grep -q "\"$V_DIRECT\"" $T/data/picks.json && ok "owner: pick saved ($r)" || bad "owner pick -> $r"
curl -s --compressed -b $J "$B/" | grep -q "Owner&#x27;s picks\|Owner's picks" && ok "home shows Owner's picks shelf to friends" || bad "no picks shelf"
r=$(curl -s -b $JO -o /dev/null -w '%{http_code}' --data "id=$RID" "$B/owner/remove"); grep -q '"status": "removed"' $T/data/requests.jsonl && ok "owner: Remove marks the request removed ($r)" || bad "owner remove -> $r"

# ---- resume
r=$(curl -s -b $J -o /dev/null -w '%{http_code}' --data "part=1&pos=12&dur=36" "$B/progress/$V_CHAP"); [ "$r" = 204 ] && ok "progress saved -> 204" || bad "progress -> $r"
curl -s -b $J "$B/watch/$V_CHAP" | grep -q "Picking up where you left off" && ok "watch page resumes" || bad "no resume line"
curl -s --compressed -b $J "$B/" | grep -q "Continue watching" && ok "home shows Continue watching for that browser" || bad "no Continue watching"
curl -s --compressed -b $JO "$B/" | grep -q "Continue watching" && bad "another browser sees Continue watching" || ok "another browser doesn't see it"

# ---- stream cap (max_streams 2 in this test config)
BIG=$V_LONG
curl -s -b $J --limit-rate 8k -o /dev/null "$B/stream/$BIG/1" & C1=$!
curl -s -b $J --limit-rate 8k -o /dev/null "$B/stream/$BIG/1" & C2=$!
sleep 1.5
r=$(curl -s -b $J -r 0-99 -o $H/busy -w '%{http_code}' "$B/stream/$V_DIRECT/1")
[ "$r" = 503 ] && grep -q "Too many people" $H/busy && ok "third stream with max_streams 2 -> 503" || bad "stream cap -> $r"
kill $C1 $C2 2>/dev/null; wait $C1 $C2 2>/dev/null; sleep 1.5
r=$(curl -s -b $J -r 0-99 -o /dev/null -w '%{http_code}' "$B/stream/$V_DIRECT/1"); [ "$r" = 206 ] && ok "after those close, streams work again" || bad "after cap -> $r"

# ---- log
grep -q "who='Smoke Tester' status=200 ms=" $T/data/logs/app.log && ok "app.log has time, path, who, status, ms" || bad "app.log format"
grep -q "$FPW\|$KEY" $T/data/logs/app.log && bad "app.log contains the password or key" || ok "app.log has no password or key"

kill $SRV 2>/dev/null; wait $SRV 2>/dev/null
kill -0 $SRV 2>/dev/null && bad "test server $SRV still running" || ok "test server (pid $SRV) stopped"
echo "RESULT: $pass passed, $fail failed" >> $OUT
cp $OUT "audits/smoke-$(date '+%Y-%m-%d-%H%M%S').txt"
cat $OUT
[ $fail = 0 ]
