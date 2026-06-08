"""Cool/Archive availability from the Cosmos audio_catalog — fast, no blob walk.

The archiver upserts one small doc per hourly FLAC (partition /device_id, with
`written_at_ms`). Current tier is a pure function of age + the fixed lifecycle
policy, so we derive Hot/Cool/Archive with **zero blob I/O and no Archive
rehydration** — the right path for Cool/Archive, which could be a huge cold set
and which `List Blobs` would walk O(n). (Hot stays a small online blob list.)

Uses the shared managed identity's account-scoped Cosmos Data Contributor role
(same as the detections repo). Degrades to empty if the container is missing.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("review.catalog")


class CatalogRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    @property
    def configured(self) -> bool:
        return bool(self._cfg.cosmos_endpoint)

    async def connect(self) -> None:
        if not self.configured:
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.catalog_container)
        log.info("audio catalog: %s/%s", self._cfg.cosmos_database, self._cfg.catalog_container)

    def derive_tier(self, written_at_ms: int) -> str:
        if not written_at_ms:
            return "Hot"
        age_days = (time.time() * 1000 - written_at_ms) / 86_400_000
        if age_days < self._cfg.cool_after_days:
            return "Hot"
        if age_days < self._cfg.archive_after_days:
            return "Cool"
        return "Archive"

    async def coverage(self) -> dict:
        """Coverage grouped by age-derived tier:
        {tier: {blobs, bytes, devices: {dev: {hours, first, last}}}}."""
        if self._container is None:
            return {}
        tiers: dict[str, dict] = {}
        query = "SELECT c.device_id, c.site, c.hour, c.size_bytes, c.written_at_ms, c.tier FROM c"
        async for d in self._container.query_items(query=query):
            # Trust the STORED tier (backfill set it correctly, tier_sync keeps it
            # current) — that's the source of truth. Age-derive only as a fallback
            # when it's absent (write-age misclassifies backfilled historical docs,
            # which were all written "today").
            tier = d.get("tier") or self.derive_tier(int(d.get("written_at_ms") or 0))
            dev = d.get("device_id") or "?"
            hour = (d.get("hour") or "").replace("/", "-") + "Z"
            t = tiers.setdefault(tier, {"blobs": 0, "bytes": 0, "devices": {}})
            t["blobs"] += 1
            t["bytes"] += int(d.get("size_bytes") or 0)
            dv = t["devices"].setdefault(dev, {"hours": 0, "first": hour, "last": hour})
            dv["hours"] += 1
            dv["first"] = min(dv["first"], hour)
            dv["last"] = max(dv["last"], hour)
        return tiers

    async def count(self) -> int:
        """Total catalog docs — confirms the archiver is actually indexing."""
        if self._container is None:
            return -1
        async for n in self._container.query_items(query="SELECT VALUE COUNT(1) FROM c"):
            return int(n)
        return 0

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._container = self._credential = None
