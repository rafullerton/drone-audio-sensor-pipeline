"""SoH history — per-heartbeat time series in Cosmos (`soh_history`).

Each verified `/v1/soh` heartbeat is upserted as one doc alongside the existing
latest-value Redis hash (`sensors:soh`, which the admin Sensors tab still reads).
The doc stores the verified payload AS-IS (schema-less: sensor types report
different fields), plus the identity/index fields the admin's history query
needs. id = "{device_id}:{captured_ms}" makes replays idempotent; partition key
/device_id keeps a device's timeline a single-partition range query.

Best-effort by contract: a Cosmos hiccup must never fail the phone's 202 (the
Redis latest-value write is the operational path). The sync azure-cosmos SDK is
used (same as the registry) — callers run writes via asyncio.to_thread.
"""

from __future__ import annotations

import logging

log = logging.getLogger("ingest.soh_history")


class SohHistoryWriter:
    def __init__(self, container) -> None:  # azure.cosmos ContainerProxy
        self._container = container

    def write(self, device_id: str, soh: dict) -> None:
        """Upsert one heartbeat doc. Sync + best-effort; run in a thread."""
        captured_ms = soh.get("captured_ms")
        doc = {
            **soh,
            "id": f"{device_id}:{captured_ms}",
            "device_id": device_id,  # partition key
        }
        try:
            self._container.upsert_item(doc)
        except Exception as exc:  # noqa: BLE001 — history is best-effort
            log.warning("soh history write failed for %s: %s", device_id, exc)
