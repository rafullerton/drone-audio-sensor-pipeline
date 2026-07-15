"""Monitor ↔ gov-sensor pairing.

A Gauger health monitor and the gov data-delivery agent run on the SAME physical
phone but are wholly independent: the gov agent delivers under an ENSCO-assigned
name (e.g. `EJ0B8`) that the monitor never knows, and the monitor reports rich SoH
under its own Barrel-Proof identity. To show them as one sensor we correlate them
cloud-side on the only thing both independently report — **position**.

Strategy (operator's call): **co-locate once, then pin by enrollment id.** On a
monitor's first fresh fix we match it to the unique nearest gov station within
[RADIUS_M] and record `enrollmentId → gov_id` in Redis (`sensors:pairing`).
Thereafter the link is deterministic by enrollment id — it survives GPS loss, a
stale fix, or the phone moving. Ambiguous matches (two gov sensors within the
radius) are left unpinned and logged; gov stations reporting 0,0 can't be
auto-matched and need a manual link.

The pin is sticky and never auto-removed here (a re-image gives a new enrollment
id → a fresh pin). Best-effort throughout: any Redis hiccup just yields no pairing.
"""

from __future__ import annotations

import json
import logging
import math
import time

log = logging.getLogger("admin.pairing")

_PAIR_HASH = "sensors:pairing"        # field = enrollment_id -> JSON pin record
RADIUS_M = 250.0                      # co-location match radius
MAX_FIX_AGE_S = 6 * 3600 + 1800       # trust a monitor fix within ~one 6 h refresh
_BOOTSTRAP_EVERY_S = 180.0            # re-scan for new pins at most this often

_last_bootstrap = 0.0                 # module-level gate (single admin process)


def _haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


async def load(rc) -> dict:
    """enrollment_id -> pin record {gov_id, gauger_id, method, distance_m, pinned_ms}."""
    if rc is None:
        return {}
    try:
        raw = await rc.hgetall(_PAIR_HASH)
    except Exception:
        return {}
    out = {}
    for k, v in raw.items():
        try:
            out[k] = json.loads(v)
        except (TypeError, ValueError):
            continue
    return out


def _has_fix(s: dict) -> bool:
    lat, lon = s.get("lat"), s.get("lon")
    return (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
            and not (lat == 0 and lon == 0))


def pin_key(s: dict) -> str | None:
    """Stable key for a monitor's pin. Prefer the enrollment id, but a Gauger runs
    UNDER Knox (not as the Device-Owner DPC), so getEnrollmentSpecificId() is empty
    — fall back to the device_id, which is the monitor's stable identity anyway."""
    return s.get("enrollment_id") or s.get("device_id")


async def refresh(rc, rows: list[dict]) -> dict:
    """Return the current pins, running a time-gated co-location bootstrap first.
    `rows` are the sensor_list dicts (monitors carry monitor_type / enrollment_id /
    loc_fix_age_s; gov stations carry origin='gov' + lat/lon)."""
    pins = await load(rc)
    global _last_bootstrap
    now = time.time()
    if rc is None or now - _last_bootstrap < _BOOTSTRAP_EVERY_S:
        return pins
    _last_bootstrap = now

    pinned_enroll = set(pins.keys())
    pinned_gov = {p.get("gov_id") for p in pins.values()}

    gaugers = [
        s for s in rows
        if s.get("monitor_type") == "gauger" and pin_key(s)
        and pin_key(s) not in pinned_enroll and _has_fix(s)
        and isinstance(s.get("loc_fix_age_s"), (int, float)) and s["loc_fix_age_s"] <= MAX_FIX_AGE_S
    ]
    if not gaugers:
        return pins
    gov = [s for s in rows if s.get("origin") in ("gov", "gov-noarchive") and _has_fix(s)]

    for g in gaugers:
        within = [
            (s, d) for s in gov if s["device_id"] not in pinned_gov
            for d in (_haversine(g["lat"], g["lon"], s["lat"], s["lon"]),) if d <= RADIUS_M
        ]
        if len(within) == 1:
            s, d = within[0]
            rec = {"gov_id": s["device_id"], "gauger_id": g["device_id"], "method": "colocated",
                   "distance_m": round(d, 1), "pinned_ms": int(now * 1000)}
            try:
                await rc.hset(_PAIR_HASH, pin_key(g), json.dumps(rec))
                pins[pin_key(g)] = rec
                pinned_gov.add(s["device_id"])
                log.info("paired monitor %s -> gov %s (%.0f m)", g["device_id"], s["device_id"], d)
            except Exception as e:  # noqa: BLE001
                log.warning("pin write failed for %s: %s", g["device_id"], e)
        elif len(within) > 1:
            log.info("ambiguous pairing for monitor %s: %d gov sensors within %.0f m (left unpinned)",
                     g["device_id"], len(within), RADIUS_M)
    return pins
