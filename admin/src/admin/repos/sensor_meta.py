"""Per-sensor Site-Tracker metadata from Cosmos `sensor_meta`.

Populated OUT of band by scripts/load_sensor_meta.py from the external Site
Tracker sheet (one doc per sensor, keyed by device_id = Azure Name). The Sensors
page left-joins these: `ids()` drives the per-row "site" toggle (shown only when
a record exists), `get()` lazy-loads one sensor's card. Best-effort — not
configured / any error => no metadata (the page just omits the toggle).
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("admin.sensor_meta")


class SensorMetaRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None
        self._ids_cache: set[str] = set()
        self._ids_at = 0.0

    @property
    def configured(self) -> bool:
        return self._container is not None

    async def connect(self) -> None:
        if not self._cfg.cosmos_endpoint or not self._cfg.cosmos_sensor_meta_container:
            log.info("sensor_meta disabled (no cosmos endpoint/container)")
            return
        try:
            from azure.cosmos.aio import CosmosClient
            from azure.identity.aio import DefaultAzureCredential

            self._credential = DefaultAzureCredential()
            self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
            db = self._client.get_database_client(self._cfg.cosmos_database)
            self._container = db.get_container_client(self._cfg.cosmos_sensor_meta_container)
            log.info("sensor_meta from cosmos %s/%s",
                     self._cfg.cosmos_database, self._cfg.cosmos_sensor_meta_container)
        except Exception as e:  # noqa: BLE001 — optional feature, never blocks startup
            log.warning("sensor_meta connect failed (%s); metadata disabled", e)
            self._container = None

    async def ids(self) -> set[str]:
        """device_ids that HAVE a metadata record — for the has_meta row flag.
        Cached 5 min: the set only changes when the loader runs, but this is
        called on every Sensors poll, so don't hit Cosmos each time."""
        if self._container is None:
            return set()
        if time.time() - self._ids_at < 300 and self._ids_cache:
            return self._ids_cache
        out: set[str] = set()
        try:
            async for r in self._container.query_items(query="SELECT c.id FROM c"):
                out.add(r["id"])
            self._ids_cache, self._ids_at = out, time.time()
        except Exception as e:  # noqa: BLE001
            log.warning("sensor_meta ids failed: %s", e)
            return self._ids_cache
        return out

    async def get(self, device_id: str) -> dict | None:
        """One sensor's metadata doc (Cosmos internal fields stripped), or None."""
        if self._container is None or not device_id:
            return None
        try:
            async for d in self._container.query_items(
                query="SELECT * FROM c WHERE c.device_id=@d",
                parameters=[{"name": "@d", "value": device_id}],
                partition_key=device_id,
            ):
                return {k: v for k, v in d.items() if not k.startswith("_")}
        except Exception as e:  # noqa: BLE001
            log.warning("sensor_meta get %s failed: %s", device_id, e)
        return None

    async def close(self) -> None:
        try:
            if self._client is not None:
                await self._client.close()
            if self._credential is not None:
                await self._credential.close()
        except Exception:  # noqa: BLE001
            pass
