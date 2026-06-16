#!/bin/bash
# Unmount the Sia media mount point and stop the server

set -e

MOUNT_POINT="${HOME}/sia-music"

echo "Unmounting ${MOUNT_POINT}..."
if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
    fusermount3 -u "$MOUNT_POINT" 2>/dev/null || umount "$MOUNT_POINT" 2>/dev/null || true
    echo "✓ Unmounted"
else
    echo "Not mounted"
fi

if [ -f /tmp/sia_media_server.pid ]; then
    PID=$(cat /tmp/sia_media_server.pid)
    if kill -0 "$PID" 2>/dev/null; then
        echo "Stopping server (PID ${PID})..."
        kill "$PID" 2>/dev/null || true
        wait "$PID" 2>/dev/null || true
        echo "✓ Server stopped"
    fi
    rm -f /tmp/sia_media_server.pid
fi
