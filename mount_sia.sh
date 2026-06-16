#!/bin/bash
# Start the Sia media server and mount it for Jellyfin via rclone

set -e

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
MOUNT_POINT="${HOME}/sia-music"
PORT=8765

mkdir -p "$MOUNT_POINT"

cd "$PROJECT_DIR"
source .venv/bin/activate

# Check if server is already running
if curl -s "http://127.0.0.1:${PORT}/" > /dev/null 2>&1; then
    echo "Sia media server already running on port ${PORT}"
else
    echo "Starting Sia media server..."
    python3 sia_media_server.py > /tmp/sia_media_server.log 2>&1 &
    SERVER_PID=$!
    echo $SERVER_PID > /tmp/sia_media_server.pid

    # Wait for server to be ready
    for i in {1..120}; do
        if curl -s "http://127.0.0.1:${PORT}/" > /dev/null 2>&1; then
            echo "✓ Server ready"
            break
        fi
        sleep 1
    done

    if ! curl -s "http://127.0.0.1:${PORT}/" > /dev/null 2>&1; then
        echo "✗ Server failed to start. Check /tmp/sia_media_server.log"
        exit 1
    fi
fi

# Mount with rclone
if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
    echo "Already mounted at ${MOUNT_POINT}"
else
    echo "Mounting via rclone..."
    rclone mount :http: "$MOUNT_POINT" \
        --http-url "http://127.0.0.1:${PORT}" \
        --vfs-cache-mode off \
        --daemon
    sleep 1
    if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
        echo "✓ Mounted at ${MOUNT_POINT}"
    else
        echo "✗ Mount failed"
        exit 1
    fi
fi

echo ""
echo "Add ${MOUNT_POINT} as a Music library in Jellyfin."
echo "Run ./unmount_sia.sh to stop."
