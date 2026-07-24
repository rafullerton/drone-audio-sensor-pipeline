#!/usr/bin/env python3
"""Ambient-temperature filler — hourly Azure Container Apps Job.

Each run:
  1. Reads the live sensor set from Redis (`sensors:soh`) and their coordinates.
  2. Fetches the current 2 m air temperature per location from Open-Meteo.
  3. Writes to the Cosmos `ambient_history` container (partition `/device_id`):
       - one doc per sensor          -> device_id=<dev>,        ambient_c
       - one per-site mean summary    -> device_id="SITE:<site>", ambient_c, n
     so the SOH graph can plot Δ-above-ambient across a *historic* window, not
     just the live in-session buffer.

Coordinates are coarsened to ~1 km (2 dp) before leaving the cluster (OPSEC).
Idempotent: each run upserts one doc per sensor/site keyed to the current hour
bucket, so a re-run within the hour overwrites rather than duplicates.

Env (AMBIENT_ prefix, mirrors the device-registry-sync job):
  AMBIENT_REDIS_URL          Redis connection string (secretref redis-url)
  AMBIENT_SOH_HASH           SoH hash key            (default sensors:soh)
  AMBIENT_COSMOS_ENDPOINT    Cosmos account endpoint
  AMBIENT_COSMOS_DATABASE    database                (default drone)
  AMBIENT_COSMOS_CONTAINER   container               (default ambient_history)
  AZURE_CLIENT_ID            user-assigned MI client id (for DefaultAzureCredential)
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.request
from collections import defaultdict

import redis
from azure.cosmos import CosmosClient
from azure.identity import DefaultAzureCredential

from site_norm import normalize_site

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ambient_filler")

REDIS_URL = os.environ["AMBIENT_REDIS_URL"]
SOH_HASH = os.getenv("AMBIENT_SOH_HASH", "sensors:soh")
COSMOS_ENDPOINT = os.environ["AMBIENT_COSMOS_ENDPOINT"]
COSMOS_DB = os.getenv("AMBIENT_COSMOS_DATABASE", "drone")
COSMOS_CONTAINER = os.getenv("AMBIENT_COSMOS_CONTAINER", "ambient_history")


def _coarsen(v: float) -> float:
    """~1 km OPSEC coarsening — round to 2 decimal places (~1.1 km)."""
    return round(float(v), 2)


def _fetch_air(coord_keys: set[str]) -> dict[str, float]:
    """Batch Open-Meteo current temperature_2m for unique 'lat,lon' keys.
    Returns {key: °C}; a failed/blocked call yields {} (the run just writes
    nothing this hour rather than crashing)."""
    if not coord_keys:
        return {}
    uniq = sorted(coord_keys)
    lats = ",".join(k.split(",")[0] for k in uniq)
    lons = ",".join(k.split(",")[1] for k in uniq)
    url = ("https://api.open-meteo.com/v1/forecast?latitude=" + lats
           + "&longitude=" + lons + "&current=temperature_2m&timezone=UTC")
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            data = json.load(resp)
    except Exception as e:  # noqa: BLE001 — best-effort; egress may be blocked
        log.warning("open-meteo fetch failed: %s", e)
        return {}
    out: dict[str, float] = {}
    items = data if isinstance(data, list) else [data]  # 1 coord -> object, not list
    for key, item in zip(uniq, items):
        try:
            out[key] = float(item["current"]["temperature_2m"])
        except (KeyError, TypeError, ValueError):
            pass
    return out


def main() -> None:
    now = time.time()
    hour = int(now // 3600) * 3600      # current hour bucket (epoch seconds)
    at_ms = hour * 1000

    r = redis.from_url(REDIS_URL, decode_responses=True, socket_timeout=15,
                       socket_connect_timeout=15)
    soh = r.hgetall(SOH_HASH)

    sensors: list[dict] = []
    coord_keys: set[str] = set()
    for dev, blob in soh.items():
        try:
            d = json.loads(blob)
        except (TypeError, ValueError):
            continue
        lat, lon = d.get("latitude"), d.get("longitude")
        if not (isinstance(lat, (int, float)) and isinstance(lon, (int, float))):
            continue
        if lat == 0 and lon == 0:       # Null-Island / no-fix — skip
            continue
        cla, clo = _coarsen(lat), _coarsen(lon)
        key = f"{cla},{clo}"
        sensors.append({"dev": dev, "site": normalize_site("", dev, "device"),
                        "lat": cla, "lon": clo, "key": key})
        coord_keys.add(key)

    if not sensors:
        log.info("no located sensors in %s — nothing to write", SOH_HASH)
        return

    temps = _fetch_air(coord_keys)
    log.info("resolved %d/%d unique-coord temps for %d located sensors",
             len(temps), len(coord_keys), len(sensors))
    if not temps:
        return

    client = CosmosClient(COSMOS_ENDPOINT, credential=DefaultAzureCredential())
    cont = client.get_database_client(COSMOS_DB).get_container_client(COSMOS_CONTAINER)

    n_dev = 0
    by_site: dict[str, list[float]] = defaultdict(list)
    for s in sensors:
        amb = temps.get(s["key"])
        if amb is None:
            continue
        cont.upsert_item({
            "id": f"{s['dev']}:{hour}",
            "device_id": s["dev"],
            "site": s["site"],
            "at_ms": at_ms,
            "ambient_c": round(amb, 1),
            "lat": s["lat"], "lon": s["lon"],
            "kind": "sensor",
        })
        n_dev += 1
        by_site[s["site"]].append(amb)

    n_site = 0
    for site, vals in by_site.items():
        if not vals:
            continue
        cont.upsert_item({
            "id": f"SITE:{site}:{hour}",
            "device_id": f"SITE:{site}",
            "site": site,
            "at_ms": at_ms,
            "ambient_c": round(sum(vals) / len(vals), 1),
            "n": len(vals),
            "kind": "site",
        })
        n_site += 1

    log.info("hour %d: wrote %d sensor docs + %d site summaries", hour, n_dev, n_site)


if __name__ == "__main__":
    main()
