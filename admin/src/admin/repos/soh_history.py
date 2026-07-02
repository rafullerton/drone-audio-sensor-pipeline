"""SoH history — per-device time series from Cosmos `soh_history`.

Ingest writes one doc per verified /v1/soh heartbeat (payload as-is, camelCase
phone fields, 90-day container TTL). This repo runs the single-partition range
query for one device and maps docs to the admin's snake_case fields (the same
mapping SensorsRepo.read_soh applies to the latest-value Redis hash), oldest
first so charts can plot without re-sorting. Azure SDKs imported lazily; not
configured / any error => [] (the Sensors page just shows no history).
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger("admin.soh_history")


def _map(d: dict) -> dict:
    bp = d.get("batteryPercent")
    temp_dc = d.get("batteryTemperatureDeciC")
    return {
        "at_ms": d.get("captured_ms") or (d.get("_ts", 0) * 1000),
        "battery_percent": bp if isinstance(bp, (int, float)) and bp >= 0 else None,
        "battery_temp_c": (temp_dc / 10.0) if isinstance(temp_dc, (int, float)) else None,
        "charging": bool(d.get("charging")),
        "cell_rssi_dbm": d.get("cellularRssiDbm"),
        "wifi_rssi_dbm": d.get("wifiRssiDbm"),
        "network_type": (d.get("networkType") or "").lower(),
    }


class SohHistoryRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    @property
    def configured(self) -> bool:
        return self._container is not None

    async def connect(self) -> None:
        if not self._cfg.cosmos_endpoint or not self._cfg.cosmos_soh_history_container:
            log.info("soh history disabled (no cosmos endpoint/container)")
            return
        from azure.cosmos.aio import CosmosClient
        from azure.identity.aio import DefaultAzureCredential

        self._credential = DefaultAzureCredential()
        self._client = CosmosClient(self._cfg.cosmos_endpoint, credential=self._credential)
        db = self._client.get_database_client(self._cfg.cosmos_database)
        self._container = db.get_container_client(self._cfg.cosmos_soh_history_container)
        log.info("soh history from cosmos %s/%s",
                 self._cfg.cosmos_database, self._cfg.cosmos_soh_history_container)

    async def history(self, device_id: str, hours: float = 24.0,
                      limit: int = 2000) -> list[dict]:
        """One device's heartbeats over the window, oldest first (chart-ready)."""
        if self._container is None or not device_id:
            return []
        cutoff_ms = int((time.time() - hours * 3600) * 1000)
        query = ("SELECT * FROM c WHERE c.device_id = @dev AND c.captured_ms >= @cutoff "
                 "ORDER BY c.captured_ms ASC OFFSET 0 LIMIT @limit")
        params = [{"name": "@dev", "value": device_id},
                  {"name": "@cutoff", "value": cutoff_ms},
                  {"name": "@limit", "value": limit}]
        out: list[dict] = []
        try:
            async for item in self._container.query_items(
                    query=query, parameters=params, partition_key=device_id):
                out.append(_map(item))
        except Exception as e:  # noqa: BLE001 — history is best-effort
            log.warning("soh history query failed for %s: %s", device_id, e)
            return []
        return out

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        if self._credential is not None:
            await self._credential.close()
        self._client = self._container = self._credential = None
