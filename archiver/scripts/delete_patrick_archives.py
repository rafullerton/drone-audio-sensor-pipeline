#!/usr/bin/env python3
"""Delete all FLAC blobs whose device_id is a GRANITE-* or PATRICK-* device.

Blob layout:  <prefix>/<device_id>/<YYYY>/<MM>/<DD>/<HH>.flac
This script walks every top-level prefix (prod/, sim/, …), matches on the
device_id segment, and deletes only .flac files.

Dry-run by default — pass --confirm to actually delete.

Usage:
    # Against production (managed identity):
    python scripts/delete_patrick_archives.py \
        --account-url https://<account>.blob.core.windows.net \
        --container audio

    # Against Azurite:
    python scripts/delete_patrick_archives.py \
        --connection-string "$AZURITE_CONN" --container audio --confirm
"""

from __future__ import annotations

import argparse
import sys

from azure.storage.blob import BlobServiceClient


PATRICK_PREFIXES = ("GRANITE", "PATRICK")


def is_patrick_flac(blob_name: str) -> bool:
    """True when the blob is a .flac whose device_id segment is GRANITE-* or PATRICK-*."""
    if not blob_name.endswith(".flac"):
        return False
    parts = blob_name.split("/")
    # layout: <prefix>/<device_id>/…  => device_id is parts[1]
    if len(parts) < 2:
        return False
    device_id = parts[1].upper()
    return device_id.startswith(PATRICK_PREFIXES)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    conn = p.add_mutually_exclusive_group(required=True)
    conn.add_argument("--connection-string", metavar="CS",
                      help="Azure Storage connection string (or Azurite)")
    conn.add_argument("--account-url", metavar="URL",
                      help="https://<account>.blob.core.windows.net (uses DefaultAzureCredential)")
    p.add_argument("--container", default="audio")
    p.add_argument("--confirm", action="store_true",
                   help="Actually delete blobs (default is dry-run)")
    args = p.parse_args()

    if args.connection_string:
        svc = BlobServiceClient.from_connection_string(args.connection_string)
    else:
        from azure.identity import DefaultAzureCredential
        svc = BlobServiceClient(args.account_url, credential=DefaultAzureCredential())

    container = svc.get_container_client(args.container)

    targets: list[str] = []
    for blob in container.list_blobs():
        if is_patrick_flac(blob.name):
            targets.append(blob.name)

    if not targets:
        print("No Patrick/GRANITE FLAC blobs found.")
        svc.close()
        return

    print(f"{'DRY RUN — ' if not args.confirm else ''}Found {len(targets)} FLAC blob(s) to delete:\n")
    for name in targets:
        print(f"  {name}")

    if not args.confirm:
        print(f"\nDry run complete. Re-run with --confirm to delete {len(targets)} blob(s).")
        svc.close()
        return

    print(f"\nDeleting {len(targets)} blob(s)...")
    failed = 0
    for name in targets:
        try:
            container.delete_blob(name)
            print(f"  deleted  {name}")
        except Exception as e:
            print(f"  FAILED   {name}: {e}", file=sys.stderr)
            failed += 1

    svc.close()
    deleted = len(targets) - failed
    print(f"\n{deleted} deleted, {failed} failed.")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
