"""Seed/sync the Cosmos ``devices`` registry from the static sensor rosters.

The canonical per-sensor metadata (site + lat/lon + origin) currently lives
scattered across the bridge rosters (``shaw_bridge.locations.STATIONS``,
``webcam_bridge.feeds.FEEDS``) and the ``INGEST_DEVICE_MAP`` env. This script
consolidates them into one durable Cosmos ``devices`` container (partition
``/device_id``) — the registry QST reads for authoritative coordinates.

It is **idempotent** (upsert by ``device_id``), so it's safe to re-run on every
deploy or whenever a roster changes. Coord-bearing rosters take precedence over
the ``INGEST_DEVICE_MAP`` gap-fill (which carries site/origin only).

Run (needs Cosmos Data Contributor via the managed identity, or COSMOS_KEY for a
local emulator)::

    COSMOS_ENDPOINT=https://…:443/ python scripts/seed_device_registry.py
    COSMOS_ENDPOINT=… DEVICES_CONTAINER=devices python scripts/seed_device_registry.py
    DRY_RUN=1 COSMOS_ENDPOINT=… python scripts/seed_device_registry.py   # print, no write

Not yet covered (follow-ups, additive): simulator fleet self-registration on
startup, and phone enrollment writing its registry doc — both dynamic/test
sources whose live coords already reach QST via the heartbeat.
"""

from __future__ import annotations

import json
import os
import pathlib
import time


def build_registry_docs(entries: list[dict], *, now_ms: int) -> list[dict]:
    """Normalize + dedupe roster ``entries`` into Cosmos ``devices`` docs.

    Each entry is ``{device_id, site?, lat?, lon?, alt?, origin?, device_type?,
    status?, source?}``. The **first** entry for a device_id wins, so callers
    list coord-bearing rosters before the site/origin-only gap-fill.
    """
    docs: dict[str, dict] = {}
    for e in entries:
        dev = str(e.get("device_id") or "").strip()
        if not dev or dev in docs:
            continue
        docs[dev] = {
            "id": dev,
            "device_id": dev,
            "site": e.get("site"),
            "lat": e.get("lat"),
            "lon": e.get("lon"),
            "alt": e.get("alt"),
            "origin": e.get("origin"),
            "device_type": e.get("device_type"),
            "status": e.get("status", "active"),
            "source": e.get("source"),
            "registered_at": now_ms,
        }
    return list(docs.values())


def _roster_entries() -> list[dict]:
    """Concrete, coord-bearing rosters. Imported lazily (per-service ``src`` on
    the path) so this module imports cleanly for unit tests without the bridges."""
    root = pathlib.Path(__file__).resolve().parents[1]
    import sys

    for svc in ("shaw_bridge", "webcam_bridge"):
        sys.path.insert(0, str(root / svc / "src"))
    from shaw_bridge.locations import STATIONS, device_id_for
    from webcam_bridge.feeds import FEEDS

    entries: list[dict] = []
    for short_id, (lat, lon, site) in STATIONS.items():
        entries.append({
            "device_id": device_id_for(short_id), "lat": lat, "lon": lon,
            "site": site, "origin": "argos", "device_type": "bridge",
            "source": "shaw_roster",
        })
    for feed in FEEDS.values():
        entries.append({
            "device_id": feed.device_id, "lat": feed.lat, "lon": feed.lon,
            "site": feed.site, "origin": "webcam", "device_type": "webcam",
            "source": "webcam_roster",
        })
    return entries


def _device_map_entries() -> list[dict]:
    """Concrete (non-wildcard) ``INGEST_DEVICE_MAP`` entries — site/origin only,
    no coords. Wildcard keys (e.g. ``ARGOS-SHAW-*``) are ingest auth rules, not
    devices, so they're skipped."""
    raw = (os.environ.get("INGEST_DEVICE_MAP") or "").strip()
    if not raw:
        return []
    try:
        mapping = json.loads(raw)
    except json.JSONDecodeError:
        return []
    out: list[dict] = []
    for dev, meta in (mapping or {}).items():
        if not dev or "*" in dev:
            continue
        meta = meta or {}
        out.append({
            "device_id": dev, "site": meta.get("site"), "origin": meta.get("origin"),
            "source": "ingest_device_map",
        })
    return out


def main() -> int:
    now_ms = int(time.time() * 1000)
    # Coord-bearing rosters first; device-map gap-fill last (first-wins dedupe).
    docs = build_registry_docs(_roster_entries() + _device_map_entries(), now_ms=now_ms)
    by_origin: dict[str, int] = {}
    for d in docs:
        by_origin[d.get("origin") or "—"] = by_origin.get(d.get("origin") or "—", 0) + 1

    if os.environ.get("DRY_RUN"):
        print(f"[seed-device-registry] DRY_RUN — {len(docs)} docs: {by_origin}")
        for d in docs:
            print(f"  {d['device_id']:<22} {d.get('origin') or '-':<7} "
                  f"{d.get('lat')},{d.get('lon')}  {d.get('site')}")
        return 0

    endpoint = os.environ.get("COSMOS_ENDPOINT")
    if not endpoint:
        raise SystemExit("COSMOS_ENDPOINT is required (or set DRY_RUN=1)")
    database = os.environ.get("COSMOS_DATABASE", "drone")
    container_name = os.environ.get("DEVICES_CONTAINER", "devices")

    from azure.cosmos import CosmosClient

    key = os.environ.get("COSMOS_KEY")  # local emulator only; prod uses identity
    if key:
        client = CosmosClient(endpoint, credential=key)
    else:
        from azure.identity import DefaultAzureCredential

        client = CosmosClient(endpoint, credential=DefaultAzureCredential())
    container = client.get_database_client(database).get_container_client(container_name)

    for d in docs:
        container.upsert_item(d)
    print(f"[seed-device-registry] upserted {len(docs)} devices to "
          f"{database}/{container_name}: {by_origin}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
