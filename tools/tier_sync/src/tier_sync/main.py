"""tier_sync — keep the Cosmos ``audio_catalog`` in step with actual blob state.

The catalog records each segment's tier at WRITE time and nothing updates it
afterwards: live segments are written Hot and the lifecycle policy ages them
(Cool 1 day after write, Archive 60 days after last access), and a rehydration
(SetBlobTier Archive->Cool — e.g. QST's archive-tier rehydration feature)
brings blobs back online in place. Either way the stored ``tier`` goes stale.
Live probe 2026-08-05: ~34k of ~39k docs carried a wrong tier, including ~21k
claiming Cool/Hot for blobs that are actually offline in Archive.

Each pass reconciles the WHOLE catalog from one flat blob listing (~a dozen
paged requests for ~56k blobs — versus per-doc property reads, which cost a
request per doc and forced the first cut to skip Archive-stored docs). Checking
every doc every pass keeps both directions honest: lifecycle archival
(online -> Archive) AND rehydration (Archive -> online). QST's rehydration flow
depends on the latter — it re-tiers the blob in place and waits for this sync
to flip the catalog doc so the hour plays through the normal path. The first
pass heals the accumulated backlog; after that, passes patch only the day's
drift.

Besides ``tier`` (+ ``tier_synced_at_ms``) two more listing fields are mirrored
into each doc:

* ``archive_status`` — ``rehydrate-pending-to-hot``/``-to-cool`` while a
  rehydration is in flight (field removed once it completes), so pending state
  is visible to any catalog reader without QST's own tracking container;
* ``last_accessed_ms`` — from last-access tracking (enabled Aug 2026; it drives
  the lifecycle's 60-days-after-last-access re-archival), so readers can show
  honest "re-archives in ~N days" countdowns.

Legacy note: the retired shaw_backfill (May 2026) wrote ~21k docs whose
``blob_path`` lacks the ``audio/`` container prefix. Until the one-time
``scripts/migrate_catalog_blob_paths.py`` migration runs, those paths are
resolved here by treating them as names inside the audio container rather than
skipping them — old backfilled hours are exactly the likeliest rehydration
targets.

Event Grid would be more immediate, but Microsoft.EventGrid isn't registered on
this (RG-scoped) subscription, so we poll. Tiers move on the once-daily
lifecycle pass and rehydrations complete in minutes (high priority) to ~15 h
(standard), so the default hourly cadence tracks both within their natural
timescales. Set ``TIERSYNC_RECONCILE_INTERVAL=0`` to run a single pass and
exit (e.g. as a scheduled job).

Auth: blob via the account-key connection string (same as the archiver); Cosmos
via managed identity (DefaultAzureCredential + AZURE_CLIENT_ID, which holds
account-scoped Cosmos Data Contributor).
"""
from __future__ import annotations

import logging
import os
import time

from azure.cosmos import CosmosClient
from azure.cosmos.exceptions import CosmosResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient

logging.basicConfig(level=getattr(logging, os.environ.get("TIERSYNC_LOG_LEVEL", "INFO")),
                    format="%(asctime)s %(levelname)s %(name)s %(message)s")
logging.getLogger("azure").setLevel(logging.WARNING)
log = logging.getLogger("tier_sync")

CONN = os.environ["TIERSYNC_BLOB_CONNECTION_STRING"]
COSMOS_EP = os.environ["TIERSYNC_COSMOS_ENDPOINT"]
COSMOS_DB = os.environ.get("TIERSYNC_COSMOS_DATABASE", "drone")
COSMOS_CONTAINER = os.environ.get("TIERSYNC_COSMOS_CONTAINER", "audio_catalog")
BLOB_CONTAINER = os.environ.get("TIERSYNC_BLOB_CONTAINER", "audio")
INTERVAL = float(os.environ.get("TIERSYNC_RECONCILE_INTERVAL", "3600"))
# The first pass heals the whole backlog (~34k drifted docs); cap the patch rate
# so that burst can't starve the shared container's RUs for live readers.
# Steady-state passes patch a handful of docs and never feel this. 0 = no cap.
PATCH_RATE = float(os.environ.get("TIERSYNC_PATCH_RATE", "25"))
# Count what a pass WOULD patch without writing — validate against prod first.
DRY_RUN = os.environ.get("TIERSYNC_DRY_RUN", "false").lower() == "true"

# Blob-name prefixes the writers use inside the container (archiver blobstore
# origin prefixes) — how a legacy container-less blob_path is recognized.
_ORIGIN_PREFIXES = ("prod/", "sim/")


def _plain(value) -> str | None:
    """String value of an SDK enum-or-string; None stays None."""
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _blob_name(blob_path: str) -> str | None:
    """Catalog ``blob_path`` -> blob name inside the storage container."""
    if blob_path.startswith(BLOB_CONTAINER + "/"):
        return blob_path[len(BLOB_CONTAINER) + 1:]
    # Legacy shaw_backfill docs recorded the path without the container prefix
    # ("prod/..."); the blob really lives at that name inside the container.
    if blob_path.startswith(_ORIGIN_PREFIXES):
        return blob_path
    return None


class TierSync:
    def __init__(self) -> None:
        self._blob = BlobServiceClient.from_connection_string(CONN)
        self._cred = DefaultAzureCredential()
        self._cat = (CosmosClient(COSMOS_EP, credential=self._cred)
                     .get_database_client(COSMOS_DB).get_container_client(COSMOS_CONTAINER))

    def _blob_state(self) -> dict[str, tuple[str | None, str | None, int | None]]:
        """One flat listing: blob name -> (tier, archive_status, last_accessed_ms)."""
        state: dict[str, tuple[str | None, str | None, int | None]] = {}
        for b in self._blob.get_container_client(BLOB_CONTAINER).list_blobs():
            last = getattr(b, "last_accessed_on", None)
            state[b.name] = (
                _plain(b.blob_tier),
                _plain(getattr(b, "archive_status", None)),
                int(last.timestamp() * 1000) if last else None,
            )
        return state

    def reconcile(self) -> tuple[int, int, int]:
        blobs = self._blob_state()
        q = ("SELECT c.id, c.device_id, c.blob_path, c.tier, c.archive_status, "
             "c.last_accessed_ms FROM c")
        checked = updated = missing = 0
        for d in self._cat.query_items(q, enable_cross_partition_query=True):
            checked += 1
            name = _blob_name(d.get("blob_path") or "")
            state = blobs.get(name) if name else None
            if state is None:
                missing += 1
                continue
            tier, archive_status, last_accessed_ms = state
            ops = []
            if tier and tier != d.get("tier"):
                ops.append({"op": "set", "path": "/tier", "value": tier})
                ops.append({"op": "set", "path": "/tier_synced_at_ms",
                            "value": int(time.time() * 1000)})
                log.info("tier drift %s: %s -> %s", d["id"], d.get("tier"), tier)
            if archive_status != d.get("archive_status"):
                if archive_status is not None:
                    ops.append({"op": "set", "path": "/archive_status",
                                "value": archive_status})
                elif "archive_status" in d:
                    # "remove" on an absent path is a Cosmos error, hence the guard.
                    ops.append({"op": "remove", "path": "/archive_status"})
            if last_accessed_ms is not None and last_accessed_ms != d.get("last_accessed_ms"):
                ops.append({"op": "set", "path": "/last_accessed_ms",
                            "value": last_accessed_ms})
            if not ops:
                continue
            if DRY_RUN:
                updated += 1
                continue
            try:
                self._cat.patch_item(item=d["id"], partition_key=d["device_id"],
                                     patch_operations=ops)
                updated += 1
            except CosmosResourceNotFoundError:
                pass  # doc deleted mid-pass (e.g. the blob-path migration re-keying)
            if PATCH_RATE > 0:
                time.sleep(1.0 / PATCH_RATE)
        log.info("reconcile pass%s: blobs=%d checked=%d updated=%d missing=%d",
                 " (DRY RUN)" if DRY_RUN else "", len(blobs), checked, updated, missing)
        return checked, updated, missing

    def run(self) -> None:
        log.info("tier_sync up: %s/%s interval=%ss", COSMOS_DB, COSMOS_CONTAINER, INTERVAL)
        while True:
            try:
                self.reconcile()
            except Exception as e:  # never die on a transient hiccup
                log.error("reconcile pass failed: %s", e)
            if INTERVAL <= 0:
                return
            time.sleep(INTERVAL)


if __name__ == "__main__":
    TierSync().run()
