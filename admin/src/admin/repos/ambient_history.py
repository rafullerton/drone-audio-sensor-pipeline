"""Ambient (2 m air temp) history — hourly per-sensor + per-site series from the
Cosmos `ambient_history` container, written by the ambient-filler Job.

Used to plot Δ-above-ambient across a historic window on the SOH graph (the live
poll already carries current air; this backfills the past). One partition per
device_id (a sensor id, or "SITE:<site>" for the per-site mean). Azure SDK is
imported lazily; not configured / any error => [] (the graph just falls back to
the live air value).
"""
from __future__ import annotations

import logging
import time

log = logging.getLogger("admin.ambient_history")


class AmbientHistoryRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    @property
    def configured(self) -> bool:
        return self._container is not None

    async def connect(self) -> None:
        if not self._cfg.cosmos_endpoint or not self._cfg.cosmos_ambient_container:
            log.info("ambient history disabled (no cosmos endpoint/container)")
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.cosmos_ambient_container)
        log.info("ambient history from cosmos %s/%s",
                 self._cfg.cosmos_database, self._cfg.cosmos_ambient_container)

    async def close(self) -> None:
        try:
            if self._client is not None:
                await self._client.close()
            if self._credential is not None:
                await self._credential.close()
        except Exception:  # noqa: BLE001
            pass

    async def history(self, device_id: str, hours: float = 24.0) -> list[dict]:
        """Hourly ambient points for one device_id (or "SITE:<site>") over the
        window, oldest first: [{at_ms, ambient_c}]. Ambient is hourly, so even a
        48 h window is <= ~48 rows — a cheap single-partition query."""
        if self._container is None or not device_id:
            return []
        cutoff_ms = int(time.time() * 1000) - int(hours * 3600 * 1000)
        q = ("SELECT c.at_ms, c.ambient_c FROM c WHERE c.device_id=@dev "
             "AND c.at_ms>=@c ORDER BY c.at_ms ASC")
        params = [{"name": "@dev", "value": device_id}, {"name": "@c", "value": cutoff_ms}]
        out: list[dict] = []
        try:
            async for d in self._container.query_items(query=q, parameters=params,
                                                       partition_key=device_id):
                at = d.get("at_ms")
                amb = d.get("ambient_c")
                if at is not None and isinstance(amb, (int, float)):
                    out.append({"at_ms": int(at), "ambient_c": float(amb)})
        except Exception as e:  # noqa: BLE001 — best-effort
            log.warning("ambient history query failed for %s: %s", device_id, e)
            return []
        return out
