#!/usr/bin/env python3
"""
HTTP media server for Sia-stored music, with Jellyfin-compatible
HTML directory listings. Designed to be mounted via rclone.

On startup the server downloads all retrievable Sia objects, reads
audio tags, and organises them into a standard Artist/Album/Track
structure. It then serves them over HTTP on localhost.

Usage:
  1. Start the server:
     python sia_media_server.py

  2. Configure rclone (one time):
     rclone config create siahttp http url http://localhost:8765

  3. Mount for Jellyfin:
     mkdir -p ~/sia-music
     rclone mount siahttp: ~/sia-music --vfs-cache-mode off --allow-other

  4. Add ~/sia-music as a Music library in Jellyfin.

Environment variables:
  SIA_INDEXER    Sia indexer URL (default: https://sia.storage)
  SIA_CACHE      Cache directory (default: /tmp/sia-media-cache)
  SIA_PORT       HTTP port (default: 8765)
"""
import asyncio
import html
import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from mutagen import File as MutagenFile
from sia_storage import (
    Builder,
    AppKey,
    AppMetadata,
    ObjectsCursor,
    uniffi_set_event_loop,
)

# Optional: use aiohttp if available, otherwise fall back to stdlib http.server
try:
    from aiohttp import web
    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False
    print("aiohttp not installed; run: pip install aiohttp")
    sys.exit(1)

# Configuration
INDEXER_URL = os.environ.get("SIA_INDEXER", "https://sia.storage")
CACHE_DIR = Path(os.environ.get("SIA_CACHE", Path.home() / ".cache" / "sia-media-server"))
PORT = int(os.environ.get("SIA_PORT", "8765"))
APP_ID = b"\x01" * 32

STATE_FILE = Path(__file__).with_suffix(".state.json")


def _load_state():
    if STATE_FILE.exists():
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {"cached": {}}


def _save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def _sanitize(name):
    import re
    if not name:
        return "Unknown"
    name = re.sub(r'[<>"/\\|?*\x00-\x1f]', "_", str(name))
    name = name.strip(". ")
    return name or "Unknown"


def _extract_tags(file_path: Path):
    try:
        audio = MutagenFile(file_path)
        if audio is None or audio.tags is None:
            return None
    except Exception:
        return None

    ext_map = {
        "MP3": ".mp3", "FLAC": ".flac", "OggVorbis": ".ogg",
        "OggOpus": ".opus", "MP4": ".m4a", "WMA": ".wma",
        "WAVE": ".wav", "AIFF": ".aiff",
    }
    type_name = type(audio).__name__
    ext = ext_map.get(type_name, "")
    if not ext and audio.mime:
        mime = audio.mime[0] if isinstance(audio.mime, list) else audio.mime
        ext = {
            "audio/mpeg": ".mp3", "audio/flac": ".flac",
            "audio/ogg": ".ogg", "audio/opus": ".opus",
            "audio/mp4": ".m4a", "audio/wav": ".wav",
        }.get(mime, "")
    if not ext:
        ext = file_path.suffix or ".bin"

    def _get(key, fb=""):
        try:
            val = audio.tags[key]
            if hasattr(val, "text"):
                val = val.text
            if isinstance(val, list):
                val = val[0]
            return str(val) if val else fb
        except Exception:
            return fb

    title = _get("TIT2") or _get("TITLE") or _get("©nam") or "Unknown Track"
    artist = _get("TPE1") or _get("ARTIST") or _get("©ART") or "Unknown Artist"
    album = _get("TALB") or _get("ALBUM") or _get("©alb") or "Unknown Album"
    tracknum = (_get("TRCK") or _get("TRACKNUMBER") or "").split("/")[0].zfill(2)

    return {"artist": artist, "album": album, "title": title,
            "tracknumber": tracknum, "ext": ext}


async def _get_sdk():
    key_file = Path(__file__).parent / "upload_jellyfin_to_sia.key.txt"
    if not key_file.exists():
        print(f"✗ App key not found at {key_file}")
        sys.exit(1)
    key_hex = key_file.read_text().strip()
    if key_hex.startswith("ed25519:"):
        key_hex = key_hex[len("ed25519:"):]
    app_key = AppKey(bytes.fromhex(key_hex))
    app_metadata = AppMetadata(
        id=APP_ID, name="Sia Media Server",
        description="Serves Jellyfin media from Sia",
        service_url="local", logo_url=None, callback_url=None,
    )
    uniffi_set_event_loop(asyncio.get_running_loop())
    builder = Builder(INDEXER_URL, app_metadata)
    sdk = await builder.connected(app_key)
    if sdk is None:
        print("✗ Could not connect to Sia")
        sys.exit(1)
    return sdk


async def _list_all_objects(sdk):
    objects = []
    cursor = None
    while True:
        events = await sdk.object_events(cursor, 100)
        for ev in events:
            if not ev.deleted:
                objects.append(ev.object)
        if len(events) < 100:
            break
        last = events[-1]
        cursor = ObjectsCursor(id=last.object.id(), after=last.updated_at)
    return objects


async def _sync_all(sdk, cache_dir: Path):
    """Download all Sia objects to cache and return index."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    # Clean up stale temp files from interrupted runs
    for tmp in cache_dir.glob("*.tmp"):
        tmp.unlink(missing_ok=True)
    for subdir in cache_dir.rglob("*.tmp"):
        subdir.unlink(missing_ok=True)

    state = _load_state()
    cached = state.get("cached", {})

    objects = await _list_all_objects(sdk)
    print(f"Found {len(objects)} object(s)")

    index = {}  # rel_path -> {"obj_id": ..., "size": ...}
    for i, obj in enumerate(objects, start=1):
        obj_id = obj.id()
        size = obj.size()
        print(f"[{i}/{len(objects)}] {obj_id[:16]}... ({size:,} bytes)")

        # Check existing cache
        if obj_id in cached:
            existing = cache_dir / cached[obj_id]["path"]
            if existing.exists() and existing.stat().st_size == size:
                print(f"  ⏭  Cached: {existing}")
                index[cached[obj_id]["path"]] = {"obj_id": obj_id, "size": size}
                continue

        # Download to temp
        tmp = tempfile.NamedTemporaryFile(dir=cache_dir, delete=False, suffix=".tmp")
        tmp_path = Path(tmp.name)
        try:
            download = sdk.download(obj)
            with open(tmp_path, "wb") as f:
                await download.write_to(f)
        except Exception as e:
            print(f"  ✗  Download failed: {e}")
            tmp_path.unlink(missing_ok=True)
            continue

        # Read tags
        tags = _extract_tags(tmp_path)
        if tags is None:
            print(f"  ⚠  Not audio, skipping")
            tmp_path.unlink()
            continue

        # Build path
        dest_dir = cache_dir / _sanitize(tags["artist"]) / _sanitize(tags["album"])
        dest_dir.mkdir(parents=True, exist_ok=True)
        track = _sanitize(tags["title"])
        if tags["tracknumber"]:
            track = f"{tags['tracknumber']} - {track}"
        dest_path = dest_dir / (track + tags["ext"])

        # Handle duplicates
        counter = 1
        orig = dest_path
        while dest_path.exists():
            dest_path = orig.with_name(f"{orig.stem} ({counter}){orig.suffix}")
            counter += 1

        tmp_path.rename(dest_path)
        rel = str(dest_path.relative_to(cache_dir))
        print(f"  ✓  {rel}")
        cached[obj_id] = {"path": rel, "size": size}
        index[rel] = {"obj_id": obj_id, "size": size}

    state["cached"] = cached
    _save_state(state)
    return index


# ------------------------------------------------------------------
# HTTP handlers
# ------------------------------------------------------------------

def _dir_listing_html(path: str, entries):
    """Generate Apache-style HTML directory listing."""
    title = f"Index of {path}"
    lines = [
        "<!DOCTYPE html>",
        "<html><head><meta charset='utf-8'>",
        f"<title>{html.escape(title)}</title></head><body>",
        f"<h1>{html.escape(title)}</h1>",
        "<hr><pre>",
    ]
    if path != "/":
        parent = "/".join(path.rstrip("/").split("/")[:-1]) or "/"
        lines.append(f'<a href="{html.escape(parent)}">../</a>')
    for name, is_dir, size in sorted(entries, key=lambda x: (not x[1], x[0].lower())):
        href = path.rstrip("/") + "/" + name if path != "/" else "/" + name
        href = href.replace("//", "/")
        if is_dir:
            lines.append(f'<a href="{html.escape(href)}/">{html.escape(name)}/</a>')
        else:
            size_str = f"{size:>10}" if size is not None else ""
            lines.append(f'<a href="{html.escape(href)}">{html.escape(name)}</a>{size_str:>14}')
    lines.extend(["</pre><hr></body></html>"])
    return "\n".join(lines)


def make_app(cache_dir: Path, index: dict):
    async def handle_root(request):
        path = request.path
        if path != "/" and not path.endswith("/"):
            raise web.HTTPMovedPermanently(path + "/")

        # Build directory entries
        entries = []
        target = cache_dir / path.lstrip("/")
        if not target.exists():
            raise web.HTTPNotFound()

        if target.is_dir():
            for child in sorted(target.iterdir()):
                size = child.stat().st_size if child.is_file() else None
                entries.append((child.name, child.is_dir(), size))
            body = _dir_listing_html(path, entries)
            return web.Response(text=body, content_type="text/html")
        else:
            # Serve file directly
            return web.FileResponse(target)

    app = web.Application()
    # Use a catch-all route for directory listings and files
    app.router.add_get("/{path:.*}", handle_root)
    return app


async def main():
    print("Connecting to Sia...")
    sdk = await _get_sdk()
    print("✓ Connected\n")

    print("Syncing objects to cache...")
    index = await _sync_all(sdk, CACHE_DIR)
    print(f"\n✓ {len(index)} audio file(s) ready\n")

    app = make_app(CACHE_DIR, index)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", PORT)
    await site.start()

    print(f"HTTP server running at http://127.0.0.1:{PORT}/")
    print("Mount with rclone:")
    print(f"  rclone config create siahttp http url http://127.0.0.1:{PORT}")
    print(f"  mkdir -p ~/sia-music && rclone mount siahttp: ~/sia-music --vfs-cache-mode off")
    print("\nPress Ctrl+C to stop")

    try:
        while True:
            await asyncio.sleep(3600)
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
