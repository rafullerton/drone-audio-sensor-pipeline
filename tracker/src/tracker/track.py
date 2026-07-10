"""The output artifact: a fused Track — one inferred path per moving object,
plus its class (car/OWA/uncertain), confidence, and kinematics. Serialises to a
GeoJSON Feature (LineString) for live map rendering."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class TrackState(str, Enum):
    TENTATIVE = "tentative"   # not yet enough sensors/fences to trust
    CONFIRMED = "confirmed"   # crossed the confirmation bar — a real moving object
    COASTING = "coasting"     # no fresh hits; head is extrapolated (live only)
    CLOSED = "closed"         # stale / finished


@dataclass
class Vertex:
    lat: float
    lon: float
    t_ms: int
    uncertainty_m: float      # ~ the acoustic radius of the sensor that placed it


@dataclass
class Track:
    track_id: str
    site: str
    cls: str                              # "owa" | "car" | "uncertain"
    confidence: float
    path: list[Vertex]                    # ordered by time — the fused polyline
    speed_mps: float
    heading_deg: float
    velocity_enu: tuple[float, float]     # (east, north) m/s
    members: list[str]                    # contributing detection / sensor ids
    fences_crossed: int
    n_sensors: int
    features: dict                        # classifier features (auditability)
    state: TrackState = TrackState.CONFIRMED
    updated_ms: int = 0

    @property
    def head(self) -> Vertex | None:
        return self.path[-1] if self.path else None

    def to_geojson(self) -> dict:
        """A GeoJSON Feature (LineString, [lon,lat] order) with track properties."""
        return {
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": [[v.lon, v.lat] for v in self.path],
            },
            "properties": {
                "track_id": self.track_id,
                "site": self.site,
                "class": self.cls,
                "confidence": round(self.confidence, 3),
                "speed_mps": round(self.speed_mps, 2),
                "heading_deg": round(self.heading_deg, 1),
                "n_sensors": self.n_sensors,
                "fences_crossed": self.fences_crossed,
                "state": self.state.value,
                "updated_ms": self.updated_ms,
                "members": self.members,
                "features": self.features,
                "head": ([self.head.lon, self.head.lat] if self.head else None),
                "uncertainty_m": [round(v.uncertainty_m, 0) for v in self.path],
            },
        }
