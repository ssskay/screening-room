#!/bin/bash
# Double-click on a Mac: starts Screening Room if it isn't running, then opens it in a new browser window,
# logged in as the owner. The first start makes config.json, the friends' password and the owner key.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PY=$(command -v python3 || echo /usr/bin/python3)
mkdir -p logs
[ -f config.json ] || cp config.example.json config.json
PORT=$("$PY" -c "import json;print(json.load(open('config.json')).get('port',5570))" 2>/dev/null || echo 5570)
URL="http://127.0.0.1:$PORT"
if ! curl -s -o /dev/null --max-time 2 "$URL/robots.txt"; then
  echo "Starting Screening Room..."
  echo "$(date '+%Y-%m-%d %H:%M:%S') launcher: starting on $URL" >> logs/server.out
  nohup "$PY" screening_room.py serve >> logs/server.out 2>&1 &
  echo $! > screening_room.pid
  for i in $(seq 1 40); do curl -s -o /dev/null --max-time 1 "$URL/robots.txt" && break; sleep 0.5; done
fi
if ! curl -s -o /dev/null --max-time 2 "$URL/robots.txt"; then
  echo "Screening Room didn't start. See logs/server.out and logs/app.log."; exit 1
fi
LINK=$("$PY" screening_room.py owner-link | sed "s#http://[^/]*#$URL#")
if [ -d "/Applications/Google Chrome.app" ]; then
  open -na "Google Chrome" --args --new-window "$LINK&next=%2F"
else
  open "$LINK&next=%2F"
fi
echo "Opened $URL. You can close this window; the site keeps running."
