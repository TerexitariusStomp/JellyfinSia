#!/usr/bin/env bash
# Quick helper to open the Sia approval URL from the upload script output
# Usage:
#   ./run_upload.sh 2>&1 | tee /tmp/sia_upload.log &
#   sleep 5
#   ./open_sia_link.sh /tmp/sia_upload.log
LOG="${1:-/tmp/sia_upload.log}"
URL=$(grep -oP 'https://sia\.storage/auth/connect/\S+' "$LOG" | head -1)
if [ -n "$URL" ]; then
    echo "Opening: $URL"
    xdg-open "$URL" 2>/dev/null || python3 -m webbrowser "$URL" 2>/dev/null || echo "No browser available. Copy this URL to your local machine: $URL"
else
    echo "No approval URL found in $LOG"
fi
