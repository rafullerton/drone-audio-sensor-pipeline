"""Tracker (codename Bloodhound) — multi-sensor track fusion for acoustic
proximity detections.

Acoustic sensors are omnidirectional proximity detectors: a detection means "a
drone was audible within ~R metres of sensor X around time T" — no bearing, no
range. So a track cannot come from one sensor; it is INFERRED from which sensors
fired, in what order, and how fast. That is also the false-positive filter: a
real intruder crossing the fences produces a coherent inbound sequence, while a
false positive is isolated or kinematically impossible.

This package is the OFFLINE fusion engine + a replay harness (plan phases P0/P1).
It is a read-only consumer of detection records and never touches the detection
pipeline. Live service + map rendering + a road prior are later phases.
"""

from .config import TrackerConfig
from .fuse import fuse
from .track import Track, TrackState

__all__ = ["TrackerConfig", "fuse", "Track", "TrackState"]
