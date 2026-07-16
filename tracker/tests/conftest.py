"""Shared helpers for building synthetic detection scenarios in local ENU metres
around a test base, so the geometry is easy to reason about."""

from __future__ import annotations

from tracker.geo import from_enu

BASE = (28.20, -80.60)          # test base centre (lat, lon)
T0 = 1_700_000_000_000          # epoch offset so times are positive ms


def ll(east_m: float, north_m: float, base=BASE):
    """ENU metres -> (lat, lon)."""
    return from_enu(east_m, north_m, base[0], base[1])


def det(sensor_id: str, east_m: float, north_m: float, t_s: float,
        score: float = 0.95, validator: str = "specter", base=BASE,
        ring: str = "owa") -> dict:
    """A detection record (store schema) at a sensor placed by ENU offset.
    ring defaults to "owa": the scenario suite exercises the OWA-ring geometric
    classifier (owa vs car). Quad-ring tracks short-circuit to class "quad"."""
    lat, lon = ll(east_m, north_m, base)
    ms = T0 + int(t_s * 1000)
    return {"device_id": sensor_id, "lat": lat, "lon": lon,
            "captured_ms": ms, "ae_peak": score, "validator": validator,
            "ring": ring, "id": f"{sensor_id}-{ms}"}


def sensor(sensor_id: str, east_m: float, north_m: float,
           fence_id=None, ring_order=None, base=BASE) -> dict:
    lat, lon = ll(east_m, north_m, base)
    return {"sensor_id": sensor_id, "lat": lat, "lon": lon,
            "fence_id": fence_id, "ring_order": ring_order}
