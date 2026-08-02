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

import json
import logging

log = logging.getLogger("ingest.soh_history")


# Known-kit fallback: OCONUS Bench (Gauger) monitors whose co-located gov station
# reports 0/0 GPS and so can't be AUTO-paired (sensors:pairing) — a manual monitor
# -> gov-station link. MIRROR of admin/src/admin/server.py::_RD_MATCH (the bench->
# (gov_id, region) map); only the gov_id is needed here. Parity-guarded by
# scripts/check_codeword_parity.py — edit both together.
KNOWN_KIT = {
    "BENCH-001": "EE0CE", "BENCH-003": "EP0E8", "BENCH-004": "EP0E5",
    "BENCH-005": "EP0E9", "BENCH-006": "EP0F9", "BENCH-010": "EE0FB",
}


def _as_dict(v):
    if isinstance(v, dict):
        return v
    try:
        return json.loads(v)
    except (TypeError, ValueError):
        return None


def monitor_soh_docs(soh_map: dict, pairs: dict,
                     known_kit: dict | None = None) -> list[tuple[str, dict]]:
    """Attribute a co-located MONITOR's SoH to the SENSOR it watches.

    Some sensors report no self-SoH — a gov station's health comes from a
    co-located Gauger/Bench monitor. Two sources resolve station -> monitor
    (mirroring admin's ``_gov_bench_pairing``): the ``sensors:pairing`` Redis hash
    (auto co-location, ``pin_key -> {gov_id, gauger_id, ...}``) and ``known_kit``
    (a static monitor_id -> gov_id fallback for OCONUS kit that can't auto-pair,
    e.g. a station at 0/0). Co-location WINS per gov_id. The monitor's latest SoH
    (``soh_map`` = the ``sensors:soh`` hash) is mapped onto the sensor's identity so
    the SENSOR's ``soh_history`` (and its archive manifest) carries health.

    Returns ``[(sensor_device_id, soh_doc)]`` — each doc is the monitor's SoH tagged
    ``soh_source="gauger"`` + ``monitor_id``, ``captured_ms`` from the monitor's report
    time. Pure — the caller de-dups by timestamp and writes. A resolved sensor whose
    monitor has no current SoH is skipped."""
    resolved: dict[str, str] = {}   # gov/sensor id -> monitor id (co-location wins)
    for prec in (pairs or {}).values():
        p = _as_dict(prec)
        if p and p.get("gov_id") and p.get("gauger_id"):
            resolved.setdefault(p["gov_id"], p["gauger_id"])
    for monitor_id, sensor_id in (known_kit or {}).items():
        if sensor_id and monitor_id:
            resolved.setdefault(sensor_id, monitor_id)
    out: list[tuple[str, dict]] = []
    for sensor_id, monitor_id in resolved.items():
        md = _as_dict(soh_map.get(monitor_id))
        if not md:
            continue
        ts = md.get("sohReportedAtMs") or md.get("captured_ms")
        if not isinstance(ts, (int, float)):
            continue
        out.append((sensor_id, {**md, "captured_ms": int(ts),
                                "soh_source": "gauger", "monitor_id": monitor_id}))
    return out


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
