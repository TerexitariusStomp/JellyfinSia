#!/usr/bin/env python3
"""
Sync music from Sia to a local Jellyfin-compatible directory.

This script enumerates all pinned objects in your Sia account, downloads them,
reads audio metadata tags, and organizes them into a standard Jellyfin music
library structure:

    Music/Artist/Album/Track.ext

Environment variables:
  SIA_INDEXER       Sia indexer URL (default: https://sia.storage)
  JELLYFIN_MUSIC    Output directory for synced music
                    (default: ~/Music/SiaSync)
"""
import asyncio
import json
import os
import re
import shutil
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

# Configuration
INDEXER_URL = os.environ.get("SIA_INDEXER", "https://sia.storage")
OUTPUT_BASE = os.environ.get("JELLYFIN_MUSIC", str(Path.home() / "Music" / "SiaSync"))
APP_ID = b"\x01" * 32

STATE_FILE = Path(__file__).with_suffix(".state.json")


def _load_state():
    if STATE_FILE.exists():
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {"synced": {}}


def _save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def _sanitize(name):
    """Make a string safe for use as a directory or file name."""
    if not name:
        return "Unknown"
    name = str(name)
    name = re.sub(r'[<>"/\\|?*\x00-\x1f]', "_", name)
    name = name.strip(". ")
    if not name:
        return "Unknown"
    return name


def _extract_tags(file_path: Path):
    """Return a dict with artist, album, title, tracknumber, ext from audio tags."""
    try:
        audio = MutagenFile(file_path)
        if audio is None or audio.tags is None:
            return None
    except Exception:
        return None

    # Determine proper extension from mutagen type
    ext_map = {
        "MP3": ".mp3",
        "FLAC": ".flac",
        "OggVorbis": ".ogg",
        "OggOpus": ".opus",
        "OggTheora": ".ogg",
        "MP4": ".m4a",
        "WMA": ".wma",
        "WavPack": ".wv",
        "APEv2File": ".ape",
        "AIFF": ".aiff",
        "WAVE": ".wav",
        "TrueAudio": ".tta",
        "Musepack": ".mpc",
    }
    type_name = type(audio).__name__
    ext = ext_map.get(type_name, "")
    if not ext and audio.mime:
        mime = audio.mime[0] if isinstance(audio.mime, list) else audio.mime
        mime_ext_map = {
            "audio/mpeg": ".mp3",
            "audio/flac": ".flac",
            "audio/ogg": ".ogg",
            "audio/opus": ".opus",
            "audio/x-ms-wma": ".wma",
            "audio/mp4": ".m4a",
            "audio/x-aiff": ".aiff",
            "audio/wav": ".wav",
            "audio/x-wav": ".wav",
            "audio/tta": ".tta",
        }
        ext = mime_ext_map.get(mime, "")
    if not ext:
        ext = file_path.suffix or ".bin"

    tags = {"artist": "Unknown Artist", "album": "Unknown Album",
            "title": "Unknown Track", "tracknumber": "", "ext": ext}

    t = audio.tags

    # Helper to safely extract a tag value
    def _get(key, fallback=""):
        try:
            val = t[key]
            if hasattr(val, "text"):  # ID3
                val = val.text
            if isinstance(val, list):
                val = val[0]
            return str(val) if val else fallback
        except Exception:
            return fallback

    # ID3 (MP3) and Vorbis/MP4 keys
    tags["title"] = _get("TIT2") or _get("TITLE") or _get("©nam") or "Unknown Track"
    tags["artist"] = _get("TPE1") or _get("ARTIST") or _get("©ART") or "Unknown Artist"
    tags["album"] = _get("TALB") or _get("ALBUM") or _get("©alb") or "Unknown Album"
    tags["tracknumber"] = _get("TRCK") or _get("TRACKNUMBER") or _get("©trk") or ""

    # Clean up tracknumber (e.g. "3/12" -> "3")
    if tags["tracknumber"]:
        tags["tracknumber"] = str(tags["tracknumber"]).split("/")[0].zfill(2)

    # Guess extension from mime type if missing
    if not tags["ext"]:
        if audio.mime:
            mime = audio.mime[0] if isinstance(audio.mime, list) else audio.mime
            ext_map = {
                "audio/mpeg": ".mp3",
                "audio/flac": ".flac",
                "audio/ogg": ".ogg",
                "audio/x-ms-wma": ".wma",
                "audio/mp4": ".m4a",
                "audio/x-aiff": ".aiff",
                "audio/wav": ".wav",
            }
            tags["ext"] = ext_map.get(mime, "")
    if not tags["ext"]:
        tags["ext"] = file_path.suffix or ".bin"

    return tags


async def _get_sdk():
    """Connect to Sia using the saved app key."""
    key_file = Path(__file__).parent / "upload_jellyfin_to_sia.key.txt"
    if not key_file.exists():
        print(f"✗ App key not found at {key_file}")
        print("   Run upload_jellyfin_to_sia.py first to authenticate.")
        sys.exit(1)

    key_hex = key_file.read_text().strip()
    if key_hex.startswith("ed25519:"):
        key_hex = key_hex[len("ed25519:"):]

    app_key = AppKey(bytes.fromhex(key_hex))
    app_metadata = AppMetadata(
        id=APP_ID,
        name="Jellyfin Sync",
        description="Syncs Jellyfin media from Sia storage",
        service_url="local",
        logo_url=None,
        callback_url=None,
    )

    uniffi_set_event_loop(asyncio.get_running_loop())
    builder = Builder(INDEXER_URL, app_metadata)
    sdk = await builder.connected(app_key)
    if sdk is None:
        print("✗ Could not connect to Sia with saved key.")
        sys.exit(1)
    return sdk


async def _list_all_objects(sdk):
    """Paginate through object_events and return all non-deleted objects."""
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


async def _sync_object(sdk, obj, output_dir: Path, state: dict):
    """Download a single Sia object and organize it for Jellyfin."""
    obj_id = obj.id()
    obj_size = obj.size()

    # Check if already synced
    synced = state.get("synced", {})
    if obj_id in synced:
        existing = output_dir / synced[obj_id]["path"]
        if existing.exists() and existing.stat().st_size == obj_size:
            print(f"  ⏭  Already synced: {existing.name}")
            return True

    # Download to temp file
    print(f"  📥  Downloading {obj_id[:16]}... ({obj_size:,} bytes)")
    try:
        download = sdk.download(obj)
        with tempfile.NamedTemporaryFile(delete=False, suffix=".tmp") as tmp:
            tmp_path = Path(tmp.name)
            with open(tmp_path, "wb") as f:
                await download.write_to(f)
    except Exception as e:
        print(f"  ✗  Download failed: {e}")
        if tmp_path.exists():
            tmp_path.unlink()
        return False

    # Try to read audio tags
    tags = _extract_tags(tmp_path)
    if tags is None:
        print(f"  ⚠  Not an audio file, skipping: {obj_id[:16]}...")
        tmp_path.unlink()
        return False

    # Build output path
    artist_dir = _sanitize(tags["artist"])
    album_dir = _sanitize(tags["album"])
    track_name = _sanitize(tags["title"])
    if tags["tracknumber"]:
        track_name = f"{tags['tracknumber']} - {track_name}"
    track_name = track_name + tags["ext"]

    dest_dir = output_dir / artist_dir / album_dir
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / track_name

    # Handle duplicates
    counter = 1
    original_dest = dest_path
    while dest_path.exists():
        stem = original_dest.stem
        dest_path = original_dest.with_name(f"{stem} ({counter}){original_dest.suffix}")
        counter += 1

    shutil.move(str(tmp_path), str(dest_path))
    rel_path = str(dest_path.relative_to(output_dir))
    print(f"  ✓  Synced: {rel_path}")

    state.setdefault("synced", {})[obj_id] = {
        "path": rel_path,
        "size": obj_size,
        "synced_at": datetime.utcnow().isoformat(),
    }
    _save_state(state)
    return True


async def main():
    output_dir = Path(OUTPUT_BASE)
    output_dir.mkdir(parents=True, exist_ok=True)

    print("Connecting to Sia...")
    sdk = await _get_sdk()
    print("✓ Connected")

    print("\nListing objects...")
    objects = await _list_all_objects(sdk)
    print(f"✓ Found {len(objects)} retrievable object(s)")

    state = _load_state()
    already_synced = len(state.get("synced", {}))
    print(f"✓ Resume state loaded ({already_synced} already synced)\n")

    audio_count = 0
    skipped = 0
    failed = 0

    for i, obj in enumerate(objects, start=1):
        print(f"[{i}/{len(objects)}]")
        result = await _sync_object(sdk, obj, output_dir, state)
        if result is True:
            audio_count += 1
        elif result is False:
            failed += 1
        else:
            skipped += 1

    print(f"\n✓ Sync complete")
    print(f"   Audio files synced: {audio_count}")
    print(f"   Skipped (already present): {skipped}")
    print(f"   Failed / non-audio: {failed}")
    print(f"\nJellyfin library path: {output_dir}")
    print("   Add this as a 'Music' library in Jellyfin.")


if __name__ == "__main__":
    asyncio.run(main())
