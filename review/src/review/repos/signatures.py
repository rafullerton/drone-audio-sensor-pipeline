"""Signature library — analyst-curated acoustic signatures.

This is the one piece of **app-owned, durable, mutable** state in the review
plane (the reason QST needs SQL: its detections/audio are read-only upstream;
only signatures + labels are read/write). Here it is:

  * MemorySignatureRepo — in-process dict (local/dev; lost on restart).
  * CosmosSignatureRepo — a SEPARATE Cosmos container, partition key ``/site``,
    **NO TTL** (signatures persist — unlike the TTL'd detections container).
    Passwordless via the app's managed identity (DefaultAzureCredential).

A signature record (QST parity): a time/frequency box on a station/channel plus
a "shift" box and label fields::

    id, site, device_id, channel,
    signal_start_epoch, signal_end_epoch, signal_freq_min, signal_freq_max,
    shift_start_epoch, shift_end_epoch, shift_freq_min, shift_freq_max,
    label: {signalType, sourceType, notes}, created_ms
"""

from __future__ import annotations

import logging
import time
import uuid

log = logging.getLogger("review.signatures")

# Fields a client may set; everything else (id, created_ms) is server-assigned.
_ALLOWED = {
    "site", "device_id", "channel",
    "signal_start_epoch", "signal_end_epoch", "signal_freq_min", "signal_freq_max",
    "shift_start_epoch", "shift_end_epoch", "shift_freq_min", "shift_freq_max",
    "label",
}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _clean(doc: dict) -> dict:
    out = {k: doc[k] for k in _ALLOWED if k in doc}
    out.setdefault("site", "—")
    return out


class MemorySignatureRepo:
    source = "memory"

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._items: dict[str, dict] = {}

    async def connect(self) -> None:
        log.info("signature library in-memory (dev; non-durable)")

    async def list(self, site: str | None = None) -> list[dict]:
        items = list(self._items.values())
        if site:
            items = [s for s in items if s.get("site") == site]
        return sorted(items, key=lambda s: s.get("created_ms", 0), reverse=True)

    async def get(self, sig_id: str) -> dict | None:
        return self._items.get(sig_id)

    async def upsert(self, doc: dict) -> dict:
        sig_id = doc.get("id") or str(uuid.uuid4())
        rec = _clean(doc)
        rec["id"] = sig_id
        rec["created_ms"] = self._items.get(sig_id, {}).get("created_ms") or _now_ms()
        self._items[sig_id] = rec
        return rec

    async def delete(self, sig_id: str) -> bool:
        return self._items.pop(sig_id, None) is not None

    async def close(self) -> None:
        self._items.clear()


class CosmosSignatureRepo:
    source = "cosmos"

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    async def connect(self) -> None:
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.signatures_container)
        log.info(
            "signature library cosmos %s/%s (partition /site, no TTL)",
            self._cfg.cosmos_database, self._cfg.signatures_container,
        )

    async def list(self, site: str | None = None) -> list[dict]:
        if site:
            query = "SELECT * FROM c WHERE c.site = @site ORDER BY c.created_ms DESC"
            params = [{"name": "@site", "value": site}]
        else:
            query = "SELECT * FROM c ORDER BY c.created_ms DESC"
            params = []
        out: list[dict] = []
        async for item in self._container.query_items(query=query, parameters=params):
            out.append(item)
        return out

    async def get(self, sig_id: str) -> dict | None:
        query = "SELECT * FROM c WHERE c.id = @id"
        async for item in self._container.query_items(
            query=query, parameters=[{"name": "@id", "value": sig_id}]
        ):
            return item
        return None

    async def upsert(self, doc: dict) -> dict:
        rec = _clean(doc)
        rec["id"] = doc.get("id") or str(uuid.uuid4())
        rec["created_ms"] = doc.get("created_ms") or _now_ms()
        # No "ttl" key on purpose — signatures must not expire.
        await self._container.upsert_item(rec)
        return rec

    async def delete(self, sig_id: str) -> bool:
        existing = await self.get(sig_id)
        if not existing:
            return False
        await self._container.delete_item(item=sig_id, partition_key=existing.get("site", "—"))
        return True

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._container = self._credential = None


def build_signature_repo(cfg):
    if cfg.signatures_source == "cosmos":
        return CosmosSignatureRepo(cfg)
    return MemorySignatureRepo(cfg)
