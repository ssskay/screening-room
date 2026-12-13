#!/bin/bash
# Double-click on a Mac: scans the media folder again, reads the info.json / chapters / subtitle files next to the
# videos, and makes stills with ffmpeg if it is installed. A running site picks up the new index by itself.
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PY=$(command -v python3 || echo /usr/bin/python3)
"$PY" screening_room.py index --stills
echo "Done. You can close this window."
