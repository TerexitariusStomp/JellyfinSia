#!/usr/bin/env python3
"""
Script to upload Jellyfin data to Sia storage with resume support.

Environment variables:
  JELLYFIN_BASE     Base path to Jellyfin data (default: /run/media/user/fe8fc026-5002-4373-8ca6-8d1efe1c4418)
  SIA_KEY           Ed25519 private key for Sia (default: hardcoded dev key)
  INDEXER_URL       Sia indexer URL (default: https://sia.storage)
"""
import asyncio
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from sia_storage import (
    Builder,
    AppKey,
    AppMetadata,
    UploadOptions,
    PinnedObject,
    uniffi_set_event_loop,
    generate_recovery_phrase,
)

# Configuration
JELLYFIN_BASE = os.environ.get(
    "JELLYFIN_BASE",
    "/run/media/user/fe8fc026-5002-4373-8ca6-8d1efe1c4418",
)
DIRECTORIES_TO_UPLOAD = [
    "jellyfin-images",  # 16GB
    "jellyfin-media/music",  # 12GB
]

# Sia configuration
INDEXER_URL = os.environ.get("INDEXER_URL", "https://sia.storage")
APP_ID = b"\x01" * 32  # 32-byte unique app ID (matches README example)
STATE_FILE = Path(__file__).with_suffix(".state.json")


def _load_state():
    """Load upload progress state from JSON file."""
    if STATE_FILE.exists():
        with open(STATE_FILE, "r") as f:
            return json.load(f)
    return {"uploaded": {}, "failed": []}


def _save_state(state):
    """Save upload progress state to JSON file."""
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def _file_hash(file_path: Path) -> str:
    """Return a stable hash for a file path + mtime + size."""
    stat = file_path.stat()
    raw = f"{file_path}|{stat.st_mtime}|{stat.st_size}"
    return hashlib.sha256(raw.encode()).hexdigest()


async def _get_sdk(app_metadata):
    """Connect to Sia using the official flow:
    request_connection -> wait_for_approval -> register(mnemonic).
    After registration the SDK returns an app key that is persisted for
    future runs (connected() can be used then)."""
    print("Initializing Sia storage connection...")
    uniffi_set_event_loop(asyncio.get_running_loop())

    key_file = Path(__file__).with_suffix(".key.txt")

    # 1) Try to reconnect with a previously saved key -----------------------
    if key_file.exists():
        key_hex = key_file.read_text().strip()
        if key_hex.startswith("ed25519:"):
            key_hex = key_hex[len("ed25519:"):]
        try:
            app_key = AppKey(bytes.fromhex(key_hex))
            builder = Builder(INDEXER_URL, app_metadata)
            sdk = await builder.connected(app_key)
            if sdk is not None:
                print("✓ Connected to Sia storage with saved key")
                return sdk
            print("⚠ Saved key not registered with indexer.")
        except Exception as e:
            print(f"⚠ Could not use saved key: {e}")

    # 2) Full onboarding flow (matches README example) ----------------------
    builder = Builder(INDEXER_URL, app_metadata)
    await builder.request_connection()
    response_url = builder.response_url()
    print(f"📋 Approval URL: {response_url}")

    # Try to open browser automatically
    try:
        import webbrowser
        webbrowser.open(response_url)
    except Exception:
        print(f"   Copy-paste command: xdg-open '{response_url}'")

    print("⏳ Waiting for approval (this may take a minute)...")
    await builder.wait_for_approval()
    print("✓ Connection approved!")

    mnemonic = generate_recovery_phrase()
    print(f"⚠ IMPORTANT – save this recovery phrase somewhere safe:")
    print(f"   {mnemonic}")

    sdk = await builder.register(mnemonic)
    print("✓ Registered and connected to Sia storage")

    # Persist the new key for future runs
    new_key = sdk.app_key()
    key_file.write_text(f"ed25519:{new_key.export().hex()}\n")
    print(f"✓ New AppKey saved to {key_file}")

    return sdk


async def upload_file(sdk, file_path: Path, sia_path: str, state: dict):
    """Upload a single file to Sia, skipping already-uploaded files."""
    file_id = _file_hash(file_path)
    if file_id in state["uploaded"]:
        print(f"  ⏭  Skipped (already uploaded): {file_path}")
        return state["uploaded"][file_id]

    try:
        with open(file_path, "rb") as f:
            obj = await sdk.upload(PinnedObject(), f, UploadOptions())
            await sdk.pin_object(obj)

        state["uploaded"][file_id] = obj.id()
        # Store path mapping so downstream tools can reconstruct structure
        state.setdefault("paths", {})[obj.id()] = str(relative_path)
        _save_state(state)
        print(f"  ✓ Uploaded: {file_path.name} ({file_path.stat().st_size:,} bytes)")
        return obj.id()
    except Exception as e:
        print(f"  ✗ Failed to upload {file_path}: {e}")
        state["failed"].append(str(file_path))
        _save_state(state)
        return None


async def upload_directory(sdk, local_dir: str, sia_base_path: str, state: dict):
    """Upload an entire directory to Sia with resume support."""
    local_path = Path(local_dir)
    if not local_path.exists():
        print(f"Directory not found: {local_dir}")
        return

    files = sorted(
        p for p in local_path.rglob("*") if p.is_file()
    )
    total_files = len(files)
    successful_uploads = sum(
        1
        for p in files
        if _file_hash(p) in state["uploaded"]
    )

    print(f"\n📁 {local_dir}")
    print(f"   Total files: {total_files} (already uploaded: {successful_uploads})")

    for i, local_file in enumerate(files, start=1):
        relative_path = local_file.relative_to(local_path)
        sia_path = f"{sia_base_path}/{relative_path}"

        print(f"   [{i}/{total_files}] {relative_path}", end=" ")
        obj_id = await upload_file(sdk, local_file, sia_path, state)
        if obj_id:
            successful_uploads += 1

    print(f"\n   Done: {successful_uploads}/{total_files} uploaded")


async def main():
    """Main upload function."""
    # Validate paths before doing any network work
    missing_paths = []
    for dir_name in DIRECTORIES_TO_UPLOAD:
        local_dir = os.path.join(JELLYFIN_BASE, dir_name)
        if not Path(local_dir).exists():
            missing_paths.append(local_dir)

    if missing_paths:
        print("✗ Jellyfin paths not found. Please mount the drive or set JELLYFIN_BASE.")
        for p in missing_paths:
            print(f"   Missing: {p}")
        sys.exit(1)

    app_metadata = AppMetadata(
        id=APP_ID,
        name="Jellyfin Uploader",
        description="Uploads Jellyfin media to Sia storage",
        service_url="local",
        logo_url=None,
        callback_url=None,
    )
    print("✓ AppMetadata created")

    sdk = await _get_sdk(app_metadata)

    state = _load_state()
    print(f"✓ Resume state loaded ({len(state['uploaded'])} files already uploaded)")

    # Upload each directory
    for dir_name in DIRECTORIES_TO_UPLOAD:
        local_dir = os.path.join(JELLYFIN_BASE, dir_name)
        sia_path = f"jellyfin/{dir_name}"
        await upload_directory(sdk, local_dir, sia_path, state)

    print("\n✓ Sync complete")
    if state["failed"]:
        print(f"⚠ {len(state['failed'])} files failed. Re-run to retry.")


if __name__ == "__main__":
    asyncio.run(main())
