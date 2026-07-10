"""Sensor / fence topology for a site.

OPTIONAL: the engine fuses tracks from detection positions alone (each detection
carries its sensor's lat/lon). Topology ADDS: fence membership (so we can require
"crossed N fences" and score inbound-toward-the-base), a protected point, and
per-sensor acoustic radius. When no topology is supplied, confirmation falls back
to a distinct-sensor count and classification skips the inbound feature.

There is no live OWA site yet, so this is defined from config when sites arrive.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .geo import haversine


@dataclass(frozen=True)
class Sensor:
    sensor_id: str
    lat: float
    lon: float
    fence_id: str | None = None       # which fence/ring this node belongs to
    ring_order: int | None = None     # 0 = outermost; higher = closer to the base
    detect_radius_m: float | None = None


@dataclass
class SiteTopology:
    site: str
    sensors: dict[str, Sensor]                 # sensor_id -> Sensor
    protected_lat: float | None = None         # the base centre (for inbound scoring)
    protected_lon: float | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "SiteTopology":
        sensors = {}
        for s in d.get("sensors", []):
            sensors[s["sensor_id"]] = Sensor(
                sensor_id=s["sensor_id"], lat=s["lat"], lon=s["lon"],
                fence_id=s.get("fence_id"), ring_order=s.get("ring_order"),
                detect_radius_m=s.get("detect_radius_m"),
            )
        return cls(site=d.get("site", ""), sensors=sensors,
                   protected_lat=d.get("protected_lat"), protected_lon=d.get("protected_lon"))

    @property
    def has_fences(self) -> bool:
        return any(s.fence_id is not None for s in self.sensors.values())

    @property
    def has_protected_point(self) -> bool:
        return self.protected_lat is not None and self.protected_lon is not None

    def fences_crossed(self, sensor_ids) -> set:
        """Distinct fence ids touched by these sensors."""
        out = set()
        for sid in sensor_ids:
            s = self.sensors.get(sid)
            if s is not None and s.fence_id is not None:
                out.add(s.fence_id)
        return out

    def radius_for(self, sensor_id: str, default: float) -> float:
        s = self.sensors.get(sensor_id)
        if s is not None and s.detect_radius_m is not None:
            return s.detect_radius_m
        return default

    def range_to_base_m(self, lat: float, lon: float) -> float | None:
        if not self.has_protected_point:
            return None
        return haversine(lat, lon, self.protected_lat, self.protected_lon)


# Convenience: an empty topology so the engine can run with no config.
EMPTY = SiteTopology(site="", sensors={})
