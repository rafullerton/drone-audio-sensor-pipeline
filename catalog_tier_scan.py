#!/usr/bin/env python3
"""
catalog_tier_scan.py — reconcile the audio_catalog's tier view with reality.

The catalog derives "online vs Archive" from a blob's age + the lifecycle policy.
That heuristic breaks for blobs the replay tool rehydrated (old blob temporarily
in Cool) and for any other manual/lifecycle exception. This scan reads each
blob's ACTUAL access tier — via one `list_blobs` enumeration, which returns the
tier for free (NO rehydration, no retrieval cost) — and patches an explicit
`access_tier` (+ `tier_checked_ms`) onto the catalog doc.

Run it daily (cron/Container App job). Ground truth, decoupled from the replay,
handles the rehydrate->re-archive bounce automatically.

Auth: DefaultAzureCredential. Env:
  BLOB_ACCOUNT_URL, BLOB_CONTAINER=audio
  CATALOG_COSMOS_ENDPOINT, CATALOG_COSMOS_DATABASE=drone, CATALOG_COSMOS_CONTAINER=audio_catalog

  catalog_tier_scan.py [--prefix prod/] [--device ARGOS-SHAW-SH006] [--dry-run]
"""
from __future__ import annotations

import argparse
import os
import time


def _env(k, d=None):
    return os.environ.get(k, d)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--prefix", default=None, help="only scan blobs under this prefix (e.g. prod/ or sim/)")
    p.add_argument("--device", default=None, help="only scan one device (prefix <origin>/<device>/ if combined with --prefix)")
    p.add_argument("--dry-run", action="store_true", help="report changes, don't write the catalog")
    p.add_argument("--blob-account-url", default=_env("BLOB_ACCOUNT_URL"))
    p.add_argument("--blob-connection-string", default=_env("BLOB_CONNECTION_STRING"),
                   help="shared-key conn string for blob (else DefaultAzureCredential)")
    p.add_argument("--blob-container", default=_env("BLOB_CONTAINER", "audio"))
    p.add_argument("--catalog-endpoint", default=_env("CATALOG_COSMOS_ENDPOINT"))
    p.add_argument("--catalog-database", default=_env("CATALOG_COSMOS_DATABASE", "drone"))
    p.add_argument("--catalog-container", default=_env("CATALOG_COSMOS_CONTAINER", "audio_catalog"))
    return p.parse_args(argv)


def _doc_id(blob_path):
    return blob_path.translate({ord(c): "_" for c in "/\\?#"})


def _device_from_path(blob_path):
    # path = "<origin>/<device_id>/YYYY/MM/DD/HH...."; device_id is the 2nd segment
    parts = blob_path.split("/")
    return parts[1] if len(parts) > 1 else None


def main(argv=None):
    args = parse_args(argv)
    from azure.storage.blob import BlobServiceClient
    from azure.cosmos import CosmosClient, exceptions as cx
    from azure.identity import DefaultAzureCredential

    cred = DefaultAzureCredential()
    if args.blob_connection_string:
        bsc = BlobServiceClient.from_connection_string(args.blob_connection_string)
    else:
        bsc = BlobServiceClient(args.blob_account_url, credential=cred)
    container = bsc.get_container_client(args.blob_container)
    catalog = (CosmosClient(args.catalog_endpoint, credential=cred)
               .get_database_client(args.catalog_database)
               .get_container_client(args.catalog_container))

    prefix = args.prefix or ""
    if args.device:
        prefix = f"{prefix}{args.device}/" if prefix else args.device

    now_ms = int(time.time() * 1000)
    scanned = patched = missing = errors = 0
    for b in container.list_blobs(name_starts_with=prefix or None):
        if not b.name.endswith(".flac"):
            continue                                   # skip manifests/non-audio
        scanned += 1
        tier = (getattr(b, "blob_tier", None) or "unknown")
        rehydrating = bool(getattr(b, "archive_status", None))
        dev = _device_from_path(b.name)
        if not dev:
            continue
        ops = [
            {"op": "set", "path": "/access_tier", "value": str(tier)},
            {"op": "set", "path": "/tier_rehydrating", "value": rehydrating},
            {"op": "set", "path": "/tier_checked_ms", "value": now_ms},
        ]
        if args.dry_run:
            patched += 1
            continue
        try:
            # catalog doc id = translate(of "<container>/<name>") to match the archiver
            catalog.patch_item(item=_doc_id(f"{container.container_name}/{b.name}"),
                               partition_key=dev, patch_operations=ops)
            patched += 1
        except cx.CosmosResourceNotFoundError:
            missing += 1   # blob with no catalog doc (archiver gap) — skip
        except Exception:
            errors += 1
        if scanned % 1000 == 0:
            print(f"  scanned {scanned} blobs, patched {patched} ...", flush=True)

    print(f"DONE: scanned {scanned}, patched {patched}, no-catalog-doc {missing}, errors {errors}"
          + (" (dry-run, no writes)" if args.dry_run else ""), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
