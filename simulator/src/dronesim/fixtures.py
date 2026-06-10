"""Fleet fixtures — the simulated sensor stations.

For load testing the cloud pipeline, ``build_fleet`` spreads the requested
number of devices across **10 US bases**, ringing each base with a small grid of
sensors (deterministic jitter, ~km-scale spread) so they don't stack on one
point. Each device's ``site_label`` is its base name; lat/lon is the jittered
position. Simulator bursts carry ``origin=sim`` so the archiver skips them (no
blob churn) and the admin groups them as R&D — load-test gear, not real sensors.
"""

from __future__ import annotations

from dataclasses import dataclass

# 10 US military bases (name, lat, lon). Assorted across the country so the fleet
# maps to a realistic CONUS spread rather than one coastline.
_BASES = (
    ("Patrick SFB",          28.2350,  -80.6100),
    ("Eglin AFB",            30.4830,  -86.5250),
    ("Shaw AFB",             33.9730,  -80.4700),
    ("Fort Liberty",         35.1390,  -79.0060),
    ("Wright-Patterson AFB", 39.8260,  -84.0480),
    ("Fort Cavazos",         31.1390,  -97.7760),
    ("Nellis AFB",           36.2360, -115.0340),
    ("Edwards AFB",          34.9050, -117.8830),
    ("Hill AFB",             41.1240, -111.9730),
    ("JB Lewis-McChord",     47.1080, -122.5780),
)
_GRID = 8           # devices per row in a base's ring before wrapping
_STEP = 0.012       # ~1.2 km per grid step (so a ring spans a few km)


@dataclass(frozen=True)
class Station:
    device_id: str
    latitude: float
    longitude: float
    site_label: str


def build_fleet(size: int) -> list[Station]:
    """Return ``size`` stations spread across the 10 bases (round-robin), each
    jittered onto a small grid around its base so positions are distinct."""
    if size <= 0:
        raise ValueError("fleet size must be positive")
    n = len(_BASES)
    stations: list[Station] = []
    for i in range(size):
        name, blat, blon = _BASES[i % n]
        k = i // n  # this device's index among the sensors at this base
        lat = blat + ((k % _GRID) - _GRID / 2) * _STEP
        lon = blon + ((k // _GRID) - _GRID / 2) * _STEP
        stations.append(Station(f"DRONE-SENSOR-{i + 1:03d}", round(lat, 5), round(lon, 5), name))
    return stations
