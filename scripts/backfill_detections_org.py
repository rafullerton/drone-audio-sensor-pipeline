#!/usr/bin/env python3
"""One-time backfill: stamp ``site_norm`` + ``org`` on existing Cosmos `detections`
docs so historical detections are org-queryable (WHERE c.org = @org), matching the
write-time stamp the validator (Phantom) + ingest (Cask) paths now apply.

WHY the exact admin mapping: RBAC is the only isolation on the shared detections
container (docs/RBAC_ABAC_KEYCLOAK_DESIGN.md §14.3). The org a doc is stamped with
MUST equal what the admin would compute when it filters — so this uses
admin/src/admin/site.py (loaded standalone) as the single source of truth, the
same module the admin reads with. The CI parity guard keeps the write-path copies
(ingest/validator) identical to it.

SAFE BY DEFAULT — dry run unless ``--apply``:
  * Dry run prints totals + the org distribution it WOULD stamp. No writes.
  * ``--apply`` patches each doc with a partial Patch (adds site_norm + org only —
    does NOT rewrite the doc, so a concurrent edge still_active/cleared upsert is
    not clobbered).
  * Idempotent / resumable: only touches docs where ``org`` is not yet defined, so
    re-running after an interruption continues where it stopped.

Note: any write updates a doc's _ts, so its native TTL countdown restarts. These
are historical, still-alive docs (expired ones are already gone); extending them a
little keeps exactly the docs we want queryable. Acceptable + intended.

Requires Cosmos DATA-PLANE access (Cosmos DB Built-in Data Contributor) for the
caller's identity — auth is passwordless via DefaultAzureCredential (az login /
managed identity). No account keys are read.

Usage:
  python scripts/backfill_detections_org.py            # dry run (default)
  python scripts/backfill_detections_org.py --apply    # do the backfill
  python scripts/backfill_detections_org.py --limit 100 --apply   # small batch first
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import pathlib
import sys
from collections import Counter

ROOT = pathlib.Path(__file__).resolve().parent.parent
ENDPOINT = os.environ.get(
    "COSMOS_ENDPOINT", "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/")
DATABASE = os.environ.get("COSMOS_DATABASE", "drone")
CONTAINER = os.environ.get("COSMOS_CONTAINER", "detections")


def load_admin_site():
    """The authoritative mapping — admin/site.py loaded in isolation (no admin
    package deps executed). This is the SAME normalization the admin reads with."""
    path = ROOT / "admin" / "src" / "admin" / "site.py"
    spec = importlib.util.spec_from_file_location("_admin_site", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="perform writes (default: dry run)")
    ap.add_argument("--limit", type=int, default=0, help="cap docs processed (0 = all)")
    args = ap.parse_args()

    site = load_admin_site()

    from azure.cosmos import CosmosClient
    from azure.cosmos import exceptions as cx
    from azure.identity import DefaultAzureCredential

    cred = DefaultAzureCredential()
    client = CosmosClient(ENDPOINT, credential=cred)
    cont = client.get_database_client(DATABASE).get_container_client(CONTAINER)

    total = list(cont.query_items("SELECT VALUE COUNT(1) FROM c",
                                  enable_cross_partition_query=True))[0]
    todo = list(cont.query_items(
        "SELECT VALUE COUNT(1) FROM c WHERE NOT IS_DEFINED(c.org)",
        enable_cross_partition_query=True))[0]
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"[{mode}] {CONTAINER}: {total} total, {todo} missing org"
          + (f" (limit {args.limit})" if args.limit else ""))
    if todo == 0:
        print("nothing to backfill — every doc already has org.")
        return 0

    # Only fetch docs that still need it (idempotent / resumable).
    q = ("SELECT c.id, c.device_id, c.site, c.origin FROM c "
         "WHERE NOT IS_DEFINED(c.org)")
    rows = cont.query_items(q, enable_cross_partition_query=True)

    dist = Counter()
    patched = skipped = failed = 0
    for r in rows:
        if args.limit and (patched + skipped + failed) >= args.limit:
            break
        site_norm = site.normalize_site(r.get("site"), r.get("device_id"), r.get("origin"))
        org = site.org_for(site_norm)
        dist[org] += 1
        did = r.get("id")
        pk = r.get("device_id")
        if not did or not pk:
            skipped += 1
            continue
        if not args.apply:
            patched += 1  # counts as "would patch"
            continue
        try:
            cont.patch_item(
                item=did, partition_key=pk,
                patch_operations=[
                    {"op": "add", "path": "/site_norm", "value": site_norm},
                    {"op": "add", "path": "/org", "value": org},
                ],
            )
            patched += 1
        except cx.CosmosHttpResponseError as e:
            failed += 1
            if failed <= 10:
                print(f"  patch failed id={did} pk={pk}: {e.status_code} {e.message[:80]}",
                      file=sys.stderr)
        if args.apply and patched and patched % 500 == 0:
            print(f"  … patched {patched}")

    verb = "patched" if args.apply else "would patch"
    print(f"\n{verb}: {patched}   skipped(no id/pk): {skipped}   failed: {failed}")
    print("org distribution:")
    for org, c in dist.most_common():
        print(f"  {org:12} {c}")
    if not args.apply:
        print("\n(dry run — no writes. re-run with --apply to backfill.)")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
