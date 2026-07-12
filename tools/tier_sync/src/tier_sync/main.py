"""tier_sync — keep the Cosmos ``audio_catalog`` ``tier`` field accurate.

The catalog records each segment's tier at WRITE time. Backfill segments are
written straight to Archive (terminal, never drifts), but live segments are
written Hot and the once-daily lifecycle pass ages them Hot->Cool->Archive — so
their stored ``tier`` goes stale. This service reconciles that: it periodically
reads each segment's ACTUAL blob tier (a metadata read — works on any tier incl.
Archive, no rehydration) and patches the doc when it differs.

Event Grid would be more immediate, but Microsoft.EventGrid isn't registered on
this (RG-scoped) subscription, so we poll instead — fine, since tiers only move
on the daily lifecycle pass. Set ``TIERSYNC_RECONCILE_INTERVAL=0`` to run a
single pass and exit (e.g. as a scheduled job).

Auth: blob via the account-key connection string (same as the archiver); Cosmos
via managed identity (DefaultAzureCredential + AZURE_CLIENT_ID, which holds
account-scoped Cosmos Data Contributor).
"""
from __future__ import annotations

import logging
import os
import time

from azure.core.exceptions import ResourceNotFoundError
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
INTERVAL = float(os.environ.get("TIERSYNC_RECONCILE_INTERVAL", "3600"))
# Archive is terminal under the lifecycle, so by default only re-check
# non-Archive docs. Set true to also catch rehydration (Archive->Hot) — rare,
# only from a manual rehydrate.
RECONCILE_ALL = os.environ.get("TIERSYNC_RECONCILE_ALL", "false").lower() == "true"


class TierSync:
    def __init__(self) -> None:
        self._blob = BlobServiceClient.from_connection_string(CONN)
        self._cred = DefaultAzureCredential()
        self._cat = (CosmosClient(COSMOS_EP, credential=self._cred)
                     .get_database_client(COSMOS_DB).get_container_client(COSMOS_CONTAINER))

    def reconcile(self) -> tuple[int, int, int]:
        where = "" if RECONCILE_ALL else "WHERE c.tier != 'Archive'"
        q = f"SELECT c.id, c.device_id, c.blob_path, c.tier FROM c {where}"
        checked = updated = missing = 0
        for d in self._cat.query_items(q, enable_cross_partition_query=True):
            checked += 1
            path = d.get("blob_path") or ""
            if "/" not in path:
                continue
            cont, name = path.split("/", 1)              # "audio/prod/.../X.flac"
            try:
                actual = self._blob.get_blob_client(cont, name).get_blob_properties().blob_tier
            except ResourceNotFoundError:
                missing += 1
                continue
            if actual and actual != d.get("tier"):
                try:
                    self._cat.patch_item(
                        item=d["id"], partition_key=d["device_id"],
                        patch_operations=[
                            {"op": "set", "path": "/tier", "value": actual},
                            {"op": "set", "path": "/tier_synced_at_ms", "value": int(time.time() * 1000)},
                        ],
                    )
                    updated += 1
                    log.info("tier drift %s: %s -> %s", d["id"], d.get("tier"), actual)
                except CosmosResourceNotFoundError:
                    pass
        log.info("reconcile pass: checked=%d updated=%d missing=%d (reconcile_all=%s)",
                 checked, updated, missing, RECONCILE_ALL)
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
