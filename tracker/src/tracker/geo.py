"""Small geo helpers — haversine distance and a local ENU (east/north metres)
tangent-plane projection. Equirectangular is exact enough at base scales (a few
km), keeps the path fit in plain metres, and avoids a projection dependency."""

from __future__ import annotations

import math

_R = 6_371_000.0  # mean earth radius, metres


def haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _R * math.asin(min(1.0, math.sqrt(a)))


def to_enu(lat: float, lon: float, ref_lat: float, ref_lon: float) -> tuple[float, float]:
    """(lat, lon) -> (east, north) metres relative to a reference point."""
    x = math.radians(lon - ref_lon) * math.cos(math.radians(ref_lat)) * _R
    y = math.radians(lat - ref_lat) * _R
    return x, y


def from_enu(x: float, y: float, ref_lat: float, ref_lon: float) -> tuple[float, float]:
    """(east, north) metres -> (lat, lon)."""
    lat = ref_lat + math.degrees(y / _R)
    lon = ref_lon + math.degrees(x / (_R * math.cos(math.radians(ref_lat))))
    return lat, lon


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Initial bearing from point 1 to point 2, degrees clockwise from north."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
