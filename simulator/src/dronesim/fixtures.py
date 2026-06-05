"""Fleet fixtures — the simulated sensor stations.

Default layout: ten stations ~500 m apart along the shoreline at Patrick SFB
(Cocoa Beach, FL), matching the operational test geometry. ``build_fleet``
trims or extends to the requested size, generating extra stations along the
same line.
"""

from __future__ import annotations

from dataclasses import dataclass

_BASE = (
    ("DRONE-SENSOR-001", 28.2150, -80.6005, "Patrick SFB coast - south boundary"),
    ("DRONE-SENSOR-002", 28.2200, -80.6005, "Patrick SFB coast - south"),
    ("DRONE-SENSOR-003", 28.2250, -80.6005, "Patrick SFB coast - south central"),
    ("DRONE-SENSOR-004", 28.2300, -80.6005, "Patrick SFB coast - central"),
    ("DRONE-SENSOR-005", 28.2350, -80.6005, "Patrick SFB coast - central"),
    ("DRONE-SENSOR-006", 28.2400, -80.6005, "Patrick SFB coast - central north"),
    ("DRONE-SENSOR-007", 28.2450, -80.6005, "Patrick SFB coast - north central"),
    ("DRONE-SENSOR-008", 28.2500, -80.6005, "Patrick SFB coast - north"),
    ("DRONE-SENSOR-009", 28.2550, -80.6005, "Patrick SFB coast - north"),
    ("DRONE-SENSOR-010", 28.2600, -80.6005, "Patrick SFB coast - north boundary"),
)

# ~0.0050 deg latitude between stations in the base layout (~550 m).
_LAT_STEP = 0.0050
_LON = -80.6005


@dataclass(frozen=True)
class Station:
    device_id: str
    latitude: float
    longitude: float
    site_label: str


def build_fleet(size: int) -> list[Station]:
    """Return ``size`` stations. Reuses the base layout, then continues the
    north-south line for any stations beyond the first ten."""
    if size <= 0:
        raise ValueError("fleet size must be positive")
    stations: list[Station] = []
    for i in range(size):
        if i < len(_BASE):
            dev, lat, lon, site = _BASE[i]
        else:
            dev = f"DRONE-SENSOR-{i + 1:03d}"
            lat = _BASE[-1][1] + (i - len(_BASE) + 1) * _LAT_STEP
            lon = _LON
            site = f"Patrick SFB coast - extended {i + 1:03d}"
        stations.append(Station(dev, lat, lon, site))
    return stations
