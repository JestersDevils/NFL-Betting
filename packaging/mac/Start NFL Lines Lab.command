#!/bin/bash
# NFL Lines Lab for macOS - double-click to start. Opens the site in your browser.
# Everything it needs is inside NFLLinesLab (Python included); your data is kept in this folder.
cd "$(dirname "$0")" || exit 1
# files downloaded from the internet are quarantined by macOS; clear that for this folder so the app can run
xattr -dr com.apple.quarantine . 2>/dev/null
chmod +x ./NFLLinesLab 2>/dev/null
echo "Starting NFL Lines Lab... (close this window or press Ctrl+C to stop)"
./NFLLinesLab "$@"
status=$?
if [ $status -ne 0 ]; then
  echo
  echo "NFL Lines Lab stopped with an error (code $status). Press Return to close."
  read -r
fi
