"""Fleet fixtures — the simulated sensor stations.

The fleet is the **BLANTONS** sensors ringing the **Buffalo Trace Distillery**
(Frankfort, KY). ``build_fleet`` lays the requested number of devices on a small
deterministic grid around the distillery (~km-scale spread, with light per-device
altitude variation) so positions are distinct. Each device is ``BLANTONS-NNN``
with ``site_label = "Buffalo Trace"``. Simulator bursts carry ``origin=sim`` so
the archiver skips them (no blob churn) and the admin groups them as R&D.
"""

from __future__ import annotations

from dataclasses import dataclass

# Buffalo Trace Distillery, Frankfort KY (Kentucky River valley, ~140 m).
_BASE_NAME = "Buffalo Trace"
_BASE_LAT = 38.2009
_BASE_LON = -84.8731
_BASE_ALT_M = 140.0
_GRID = 8           # devices per row in the ring before wrapping
_STEP = 0.0015      # ~150 m per grid step (the distillery campus is small)
_ALT_STEP_M = 3.0   # gentle altitude variation across the grid


@dataclass(frozen=True)
class Station:
    device_id: str
    latitude: float
    longitude: float
    site_label: str
    altitude: float


def build_fleet(size: int) -> list[Station]:
    """Return ``size`` BLANTONS stations on a small grid around Buffalo Trace."""
    if size <= 0:
        raise ValueError("fleet size must be positive")
    stations: list[Station] = []
    for i in range(size):
        row = (i % _GRID) - _GRID / 2
        col = (i // _GRID) - _GRID / 2
        lat = _BASE_LAT + row * _STEP
        lon = _BASE_LON + col * _STEP
        alt = _BASE_ALT_M + (row + col) * _ALT_STEP_M
        stations.append(Station(
            f"BLANTONS-{i + 1:03d}", round(lat, 5), round(lon, 5),
            _BASE_NAME, round(alt, 1),
        ))
    return stations
