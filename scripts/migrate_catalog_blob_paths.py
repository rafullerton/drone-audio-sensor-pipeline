#!/usr/bin/env python3
"""One-time catalog migration: give legacy backfill docs their container prefix.

The retired shaw_backfill (May 2026) recorded each catalog doc's ``blob_path``
WITHOUT the storage-container prefix ("prod/<dev>/.../HH.flac" instead of
"audio/prod/...") and derived the doc ``id`` from that unprefixed path. Live
probe 2026-08-05: 21,293 such docs (all hourly, ~10 ARGOS-SHAW units), and
every one's blob verified present in the ``audio`` container. Two consequences
(QST repo, docs/known-issues/2026-06-16-backfill-blob-path.md):

* consumers that split ``blob_path`` on the first "/" resolve a container named
  "prod", which doesn't exist — QST needed a parse workaround, and any
  path-keyed consumer (e.g. tier_sync) would misresolve exactly these docs;
* where the live archiver had already cataloged the hour, the differing id made
  the backfill upsert a SECOND doc (1,238 twins) instead of replacing it.

Per malformed doc this rewrites, in place:

  new blob_path = "audio/" + old blob_path
  new id        = new blob_path with "/\\?#" -> "_"   (same scheme as writers)
  upsert the re-keyed doc — this REPLACES the stale live-archiver twin where
  one exists (the backfill re-wrote the blob itself, so the backfill doc
  describes the current bytes) — then delete the old malformed doc.

Stored ``tier`` values are deliberately NOT touched: tools/tier_sync reconciles
tiers for the whole catalog against actual blob state.

SAFE BY DEFAULT — dry run unless ``--apply``:
  * Dry run prints what would change (totals incl. twin replacements). No writes.
  * Idempotent / resumable: only docs whose ``blob_path`` lacks the prefix are
    selected, so a re-run continues where an interrupted one stopped. A crash
    between upsert and delete leaves both docs; the re-run re-upserts (no-op)
    and then deletes.

Requires Cosmos DATA-PLANE access (Cosmos DB Built-in Data Contributor) —
passwordless via DefaultAzureCredential (az login / managed identity), or set
MIGRATE_COSMOS_KEY.

Config (env):
  MIGRATE_COSMOS_ENDPOINT   (required)
  MIGRATE_COSMOS_DATABASE   (default "drone")
  MIGRATE_COSMOS_CONTAINER  (default "audio_catalog")
  MIGRATE_COSMOS_KEY        (optional; else DefaultAzureCredential)

Usage:
  python scripts/migrate_catalog_blob_paths.py                    # dry run
  python scripts/migrate_catalog_blob_paths.py --limit 20 --apply # trial batch
  python scripts/migrate_catalog_blob_paths.py --apply            # full run
"""
from __future__ import annotations

import argparse
import os
import sys
import time

from azure.cosmos import CosmosClient
from azure.cosmos.exceptions import CosmosResourceNotFoundError

CONTAINER_PREFIX = "audio/"
ORIGIN_PREFIXES = ("prod/", "sim/")
# Same id scheme as the writers (archiver / argos_backfill migrate_unit).
_ID_TRANS = {ord(c): "_" for c in "/\\?#"}


def _container():
    endpoint = os.environ.get("MIGRATE_COSMOS_ENDPOINT", "").strip()
    if not endpoint:
        sys.exit("MIGRATE_COSMOS_ENDPOINT is required")
    key = os.environ.get("MIGRATE_COSMOS_KEY", "").strip()
    if key:
        credential = key
    else:
        from azure.identity import DefaultAzureCredential
        credential = DefaultAzureCredential()
    return (CosmosClient(endpoint, credential=credential)
            .get_database_client(os.environ.get("MIGRATE_COSMOS_DATABASE", "drone"))
            .get_container_client(os.environ.get("MIGRATE_COSMOS_CONTAINER", "audio_catalog")))


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Prefix legacy backfill catalog docs' blob_path with the "
                    "storage container and re-key their ids (dry run by default).")
    ap.add_argument("--apply", action="store_true",
                    help="perform the writes (default: dry run, no writes)")
    ap.add_argument("--limit", type=int, default=0,
                    help="stop after N docs — for a small trial batch")
    ap.add_argument("--sleep", type=float, default=0.02,
                    help="pause between docs in seconds, to keep the RU burst "
                         "polite on the shared container (default 0.02)")
    args = ap.parse_args()

    cat = _container()
    q = "SELECT * FROM c WHERE NOT STARTSWITH(c.blob_path, 'audio/')"
    fixed = twins = skipped = 0
    for doc in cat.query_items(q, enable_cross_partition_query=True):
        path = doc.get("blob_path") or ""
        if not path.startswith(ORIGIN_PREFIXES):
            print(f"SKIP unrecognized blob_path shape: id={doc.get('id')!r} path={path!r}")
            skipped += 1
            continue

        new_path = CONTAINER_PREFIX + path
        new_id = new_path.translate(_ID_TRANS)
        try:
            cat.read_item(item=new_id, partition_key=doc["device_id"])
            twin = True
        except CosmosResourceNotFoundError:
            twin = False

        if args.apply:
            new_doc = {k: v for k, v in doc.items() if not k.startswith("_")}
            new_doc["id"] = new_id
            new_doc["blob_path"] = new_path
            cat.upsert_item(new_doc)
            cat.delete_item(item=doc["id"], partition_key=doc["device_id"])
        fixed += 1
        twins += int(twin)
        if fixed <= 5 or fixed % 1000 == 0:
            verb = "migrated" if args.apply else "would migrate"
            print(f"{verb} [{fixed}] {doc['id']} -> {new_id}"
                  + ("  (replaces live-archiver twin)" if twin else ""))
        if args.sleep > 0:
            time.sleep(args.sleep)
        if args.limit and fixed >= args.limit:
            print(f"--limit {args.limit} reached, stopping")
            break

    mode = "APPLIED" if args.apply else "DRY RUN (nothing written)"
    print(f"\n{mode}: {fixed} docs re-keyed ({twins} replaced a live-archiver twin), "
          f"{skipped} skipped as unrecognized")


if __name__ == "__main__":
    main()
