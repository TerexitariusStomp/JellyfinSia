# Sia → Jellyfin Music Bridge

This project provides several ways to make music stored on the Sia
Decentralized Cloud playable through Jellyfin.

## Files

| File | Purpose |
|------|---------|
| `upload_jellyfin_to_sia.py` | Uploads your Jellyfin music library to Sia |
| `sync_sia_to_jellyfin.py` | **One-way sync:** Downloads everything from Sia to a local Jellyfin-compatible folder |
| `sia_media_server.py` | **Streaming:** HTTP server that serves Sia objects on-demand (used with rclone mount) |
| `mount_sia.sh` | Starts the streaming server and mounts it for Jellyfin |
| `unmount_sia.sh` | Stops the streaming server and unmounts |

## Quick Start (Streaming — no persistent local copies)

This is the recommended approach if you want Jellyfin to read directly
from Sia without keeping a full local copy of your library.

### Prerequisites

The virtual environment already contains the required Python packages.
`rclone` is used as a static binary (no root needed).

```bash
cd /home/user/CascadeProjects
source .venv/bin/activate
```

### 1. Mount Sia as a filesystem

```bash
./mount_sia.sh
```

This will:
1. Connect to Sia using your saved app key
2. Download all retrievable music objects (reading tags to organise them)
3. Start an HTTP server on `localhost:8765`
4. Mount the HTTP server via rclone to `~/sia-music`

The initial sync may take a few minutes depending on how many files
are stored in Sia. After that, playback is instant.

### 2. Add to Jellyfin

1. Open Jellyfin in your browser (`http://localhost:8096`)
2. Go to **Dashboard → Libraries**
3. Click **Add Media Library**
4. Content type: **Music**
5. Click the **+** button and add the folder: `~/sia-music`
6. Finish the wizard and scan the library

### 3. Unmount when done

```bash
./unmount_sia.sh
```

## Alternative: One-Way Local Sync

If you prefer to keep a permanent local copy (e.g., for offline playback),
use the sync script:

```bash
source .venv/bin/activate
python3 sync_sia_to_jellyfin.py
```

Files are saved to `~/Music/SiaSync` (or set `JELLYFIN_MUSIC`).
Point Jellyfin at that folder instead.

## How it works

The `sia_media_server.py` script enumerates all pinned objects in your
Sia account via the official `sia_storage` SDK. It downloads each file
to a temporary cache directory, reads audio metadata tags (artist, album,
title), and re-organises them into a standard Jellyfin structure:

```
Artist/
  Album/
    Track.mp3
```

An HTTP server then presents this tree as HTML directory listings.
`rclone mount` exposes the HTTP tree as a local FUSE filesystem that
Jellyfin can read like any other folder.

## Uploading new music to Sia

If you add new music to your Jellyfin library and want to push it to Sia:

```bash
source .venv/bin/activate
python3 upload_jellyfin_to_sia.py
```

The uploader now also stores the original path mapping in its state file,
which helps future sync/playback tools reconstruct the directory layout.

## Environment variables

| Variable | Default | Description |
|----------|---------|-------------|
| `SIA_INDEXER` | `https://sia.storage` | Sia indexer URL |
| `SIA_CACHE` | `~/.cache/sia-media-server` | Local cache for the streaming server |
| `SIA_PORT` | `8765` | HTTP port for the streaming server |
| `JELLYFIN_BASE` | `/run/media/user/...` | Base path to your Jellyfin data |
| `JELLYFIN_MUSIC` | `~/Music/SiaSync` | Output folder for the sync script |

## Troubleshooting

### "Server failed to start"

Check `/tmp/sia_media_server.log` for errors. Make sure your Sia app
key exists at `upload_jellyfin_to_sia.key.txt`.

### Duplicate tracks

If you ran the sync or server multiple times, you may see files with
names like `Track (1).mp3`. These are separate Sia objects that share
the same metadata tags. You can remove duplicates from Sia by deleting
the extra objects, or simply leave them — Jellyfin will handle them.

### Missing files

The Sia object list (`object_events`) only shows objects that are
currently pinned and indexed. If you uploaded files but they no longer
appear, your Sia account may need more funds to keep them pinned.

### Cache size

The streaming server caches downloaded files so re-plays are instant.
Cache files are stored under `~/.cache/sia-media-server` by default.
You can delete this folder at any time; the server will re-download
what it needs.
