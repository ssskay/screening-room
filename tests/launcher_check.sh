#!/bin/bash
# Runs both Mac launchers without opening a browser (SR_NO_OPEN=1) against a temporary config and data folder:
# the site starts, the owner link logs in, Rebuild index rebuilds the catalog. Stops the server it started by pid.
# Results: tests/last_run_launchers.txt
cd "$(dirname "$0")/.."
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PORT=${PORT:-5595}; B="http://127.0.0.1:$PORT"
T=$(mktemp -d "${TMPDIR:-/tmp}/sr-launch.XXXXXX"); OUT=tests/last_run_launchers.txt
pass=0; fail=0
ok(){ echo "PASS  $*" >> $OUT; pass=$((pass+1)); }
bad(){ echo "FAIL  $*" >> $OUT; fail=$((fail+1)); }
echo "launcher check $(date '+%Y-%m-%d %H:%M:%S') on port $PORT (data $T)" > $OUT
cat > $T/config.json <<CFG
{"media_folder": "$PWD/sample-library", "data_folder": "$T/data", "port": $PORT, "collections_file": "$PWD/collections.example.json"}
CFG
export SR_CONFIG=$T/config.json SR_NO_OPEN=1 PYTHONDONTWRITEBYTECODE=1
[ -f screening_room.pid ] && mv screening_room.pid $T/previous.pid
bash "Open Screening Room.command" > $T/open.out 2>&1
SRV=$(cat screening_room.pid 2>/dev/null)
[ -f $T/previous.pid ] && mv $T/previous.pid screening_room.pid || mv screening_room.pid $T/launcher.pid 2>/dev/null
curl -s -o /dev/null --max-time 2 "$B/robots.txt" && ok "Open Screening Room.command started the site (pid $SRV)" || bad "site not running: $(tail -3 $T/open.out)"
grep -q "^Owner link: http://127.0.0.1:$PORT/login?key=" $T/open.out && ok "it printed the owner link instead of opening a browser" || bad "no owner link: $(cat $T/open.out)"
LINK=$(grep "^Owner link:" $T/open.out | sed 's/^Owner link: //')
r=$(curl -s -c $T/jar -o /dev/null -w '%{http_code} %{redirect_url}' "$LINK"); grep -q sr_owner $T/jar && ok "owner link logs in ($r)" || bad "owner link -> $r"
r=$(curl -s -b $T/jar -o /dev/null -w '%{http_code}' "$B/owner"); [ "$r" = 200 ] && ok "owner page opens with that session" || bad "owner page -> $r"
sleep 3   # the first start builds the index in the background
b1=$(python3 -c "import json;print(json.load(open('$T/data/catalog.json'))['built'])" 2>/dev/null)
sleep 1.2
bash "Rebuild index.command" > $T/rebuild.out 2>&1
b2=$(python3 -c "import json;print(json.load(open('$T/data/catalog.json'))['built'])" 2>/dev/null)
[ -n "$b2" ] && [ "$b1" != "$b2" ] && grep -q "^index:" $T/rebuild.out && ok "Rebuild index.command rebuilt the catalog ($b1 -> $b2): $(grep '^index:' $T/rebuild.out)" || bad "rebuild: $b1 -> $b2 $(tail -2 $T/rebuild.out)"
grep -q "^stills:" $T/rebuild.out && ok "and made stills: $(grep '^stills:' $T/rebuild.out)" || bad "no stills line"
n=$(curl -s -b $T/jar "$B/" | grep -o 'class="card"' | wc -l | tr -d ' '); [ "$n" -gt 5 ] && ok "home page shows the rebuilt library ($n cards)" || bad "home has $n cards"
[ -n "$SRV" ] && kill $SRV 2>/dev/null; sleep 1
curl -s -o /dev/null --max-time 2 "$B/robots.txt" && bad "server still answering after kill $SRV" || ok "server stopped (pid $SRV)"
echo "RESULT: $pass passed, $fail failed" >> $OUT
cat $OUT
[ $fail = 0 ]
