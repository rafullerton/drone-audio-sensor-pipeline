#!/usr/bin/env python3
"""List archived blobs to prove the prefix layout and tiers.

    python scripts/verify_blobs.py --connection-string "$AZURITE_CONN" --container audio
"""

from __future__ import annotations

import argparse

from azure.storage.blob import BlobServiceClient


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--connection-string", required=True)
    p.add_argument("--container", default="audio")
    p.add_argument("--prefix", default="", help="filter, e.g. sim/ or prod/")
    args = p.parse_args()

    svc = BlobServiceClient.from_connection_string(args.connection_string)
    container = svc.get_container_client(args.container)
    total = 0
    by_prefix: dict[str, int] = {}
    for blob in container.list_blobs(name_starts_with=args.prefix or None):
        top = blob.name.split("/", 1)[0]
        by_prefix[top] = by_prefix.get(top, 0) + 1
        total += 1
        tier = getattr(blob, "blob_tier", None)
        size = blob.size or 0
        print(f"  {blob.name:<48} {size:>10} B  tier={tier}")
    print(f"\n{total} blobs; by top-level prefix: {by_prefix}")
    svc.close()


if __name__ == "__main__":
    main()
