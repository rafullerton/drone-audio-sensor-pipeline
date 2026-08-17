"""Stored magnetometer anomaly events — Cosmos `mag_anomalies`.

Ingest writes one doc per detected event (partition key `/device_id`, id
`{sensor}:{start_ms}` so a replayed frame upserts over itself, 365-day TTL).
This is the ONLY store — no Redis ring, no blob of its own. Ask the pipeline
chat for schema changes.

These are NOT the same as the events the magnetometer page computes live. The
live list is derived from the raw frames in the window being viewed; this is
what ingest committed at the time. They should agree, and where they don't, the
live trace is the evidence.

⚠ TWO THINGS THAT MUST SURVIVE INTO THE UI, both properties of the physics:

* **The azimuth is MAGNETIC, not true.** No declination is applied (~+4-5° E at
  the Jordan sites) because there is no declination model here, and a wrong
  correction is worse than a labelled raw one.
* **A dipole gives an AXIS, not a direction.** A mass passing north and one
  passing south leave the same residual, which is why every doc carries
  `azimuth_alt_deg` and `ambiguous` is always true. Both ends get drawn.
  Committing to one is a coin flip presented as a fact.

`truncated_start`/`truncated_end` mean the event touched a frame boundary and
may be one half of a longer pass — frames are contiguous, so a real pass CAN
split in two. Ingest flags rather than stitches them because its replicas share
no memory, so the flag is the only honest thing to show.

⚠ QUALITY IS NOT VALIDATED (detector chat owns this from 2026-08-17). Live
events peak 1.7-2.2 µT against a 1.5 threshold, mostly at the 100 ms minimum
duration, versus a measured quiescent max of 1.2-1.4. They are probably noise
tails, not vehicle passes, and the page says so.
"""

from __future__ import annotations

import logging

log = logging.getLogger("admin.mag_anomalies")

# One sensor's timeline is a single-partition range query on an indexed field,
# so a window read is cheap. Capped anyway: a page cannot use thousands, and an
# unbounded read is how a quiet container becomes an expensive one later.
MAX_EVENTS = 500


def _map(d: dict) -> dict:
    """Cosmos doc -> what the page needs, without the system fields."""
    return {
        "id": d.get("id"),
        "device_id": d.get("device_id"),
        "monitor_id": d.get("monitor_id"),
        "site": d.get("site_norm"),
        "org": d.get("org"),
        "start_ms": int(d.get("start_ms") or 0),
        "duration_ms": int(d.get("duration_ms") or 0),
        "peak_ut": float(d.get("peak_ut") or 0.0),
        # Both ends, always. `ambiguous` is always true in the store; it is kept
        # as sent rather than assumed, so a future non-ambiguous detector would
        # come through correctly instead of silently rendering as an axis.
        "azimuth_deg": d.get("azimuth_deg"),
        "azimuth_alt_deg": d.get("azimuth_alt_deg"),
        "ambiguous": bool(d.get("ambiguous", True)),
        "north": d.get("north") or "magnetic",
        "samples": d.get("samples"),
        "truncated": bool(d.get("truncated_start") or d.get("truncated_end")),
        "truncated_start": bool(d.get("truncated_start")),
        "truncated_end": bool(d.get("truncated_end")),
        "threshold_ut": d.get("threshold_ut"),
        "detector": d.get("detector"),
    }


class MagAnomalyRepo:
    """Read-only. Not configured / any error => [], so the panel just stays empty
    rather than taking the magnetometer page down with it."""

    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client = None
        self._credential = None
        self._container = None

    @property
    def configured(self) -> bool:
        return self._container is not None

    async def connect(self) -> None:
        if not self._cfg.cosmos_endpoint or not self._cfg.cosmos_mag_anomalies_container:
            log.info("mag anomalies disabled (no cosmos endpoint/container)")
            return
        try:
            from azure.cosmos.aio import CosmosClient
            from azure.identity.aio import DefaultAzureCredential

            self._credential = DefaultAzureCredential()
            self._client = CosmosClient(self._cfg.cosmos_endpoint,
                                        credential=self._credential)
            db = self._client.get_database_client(self._cfg.cosmos_database)
            self._container = db.get_container_client(
                self._cfg.cosmos_mag_anomalies_container)
            log.info("mag anomalies from cosmos %s/%s", self._cfg.cosmos_database,
                     self._cfg.cosmos_mag_anomalies_container)
        except Exception as e:  # noqa: BLE001
            log.warning("mag anomalies connect failed: %s", e)
            self._container = None

    async def events(self, device: str, start_ms: int, end_ms: int,
                     limit: int = MAX_EVENTS) -> list[dict]:
        """Events overlapping a window for ONE sensor, newest first.

        Overlap, not "starts inside": an event carries a duration, and one that
        began just before the window is still visible in it. Same rule the frame
        reader uses, for the same reason.
        """
        if self._container is None or not device:
            return []
        q = ("SELECT * FROM c WHERE c.device_id = @d "
             "AND c.start_ms <= @hi AND (c.start_ms + c.duration_ms) >= @lo "
             "ORDER BY c.start_ms DESC")
        params = [{"name": "@d", "value": device},
                  {"name": "@lo", "value": int(start_ms)},
                  {"name": "@hi", "value": int(end_ms)}]
        out = []
        try:
            # partition_key pins this to one physical partition — the whole point
            # of ingest keying on the sensor.
            it = self._container.query_items(query=q, parameters=params,
                                             partition_key=device)
            async for d in it:
                out.append(_map(d))
                if len(out) >= limit:
                    break
        except Exception as e:  # noqa: BLE001
            log.warning("mag anomaly query failed for %s: %s", device, e)
            return []
        return out

    async def recent(self, start_ms: int, end_ms: int,
                     limit: int = MAX_EVENTS) -> list[dict]:
        """Events across ALL sensors in a window, newest first.

        Cross-partition on purpose: you cannot pick the right sensor until you
        know which one saw something, so browsing has to come before choosing.
        `/start_ms` is indexed for range + ORDER BY, and the container holds
        events rather than frames, so the fan-out is small and bounded.
        """
        if self._container is None:
            return []
        q = ("SELECT * FROM c WHERE c.start_ms <= @hi "
             "AND (c.start_ms + c.duration_ms) >= @lo ORDER BY c.start_ms DESC")
        params = [{"name": "@lo", "value": int(start_ms)},
                  {"name": "@hi", "value": int(end_ms)}]
        out = []
        try:
            it = self._container.query_items(query=q, parameters=params)
            async for d in it:
                out.append(_map(d))
                if len(out) >= limit:
                    break
        except Exception as e:  # noqa: BLE001
            log.warning("mag anomaly sweep failed: %s", e)
            return []
        return out

    async def close(self) -> None:
        for c in (self._client, self._credential):
            try:
                if c is not None:
                    await c.close()
            except Exception:  # noqa: BLE001
                pass
