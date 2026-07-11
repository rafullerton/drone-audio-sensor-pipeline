"""Turn raw detection records into per-sensor events.

Input detections are the existing store's schema: each carries the SENSOR's
position in lat/lon (the detection is anchored where the sensor is — phones are
sensors, never the moving target), a score (ae_peak), a validator, and several
time fields. We pick one clock (config), collapse a sensor's repeated hits into
a single event, and stamp the peak-score time as ~closest approach.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .config import TrackerConfig


@dataclass
class SensorEvent:
    sensor_id: str
    lat: float
    lon: float
    t_peak: int          # ms, chosen clock, at max score (≈ closest approach)
    t_start: int
    t_end: int
    peak_score: float
    n_hits: int
    validator: str
    det_ids: list[str]
    ring: str = "quad"   # "quad" | "owa" — drives default acoustic radius


def _time_of(det: dict, cfg: TrackerConfig) -> int | None:
    for f in (cfg.clock_field, *cfg.clock_fallbacks):
        v = det.get(f)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return None


def _num(v):
    return v if isinstance(v, (int, float)) else None


def eventize(detections: list[dict], cfg: TrackerConfig) -> list[SensorEvent]:
    """Group detections by sensor, merging hits within event_merge_gap_s."""
    # normalise + drop rows we can't place or time
    rows = []
    for d in detections:
        lat, lon, t = _num(d.get("lat")), _num(d.get("lon")), _time_of(d, cfg)
        if lat is None or lon is None or t is None:
            continue
        v = (d.get("validator") or d.get("model_name") or "").lower()
        ring = "owa" if (d.get("ring") == "owa"
                         or "thrifty" in v or "owa" in v) else "quad"
        rows.append({
            "sensor_id": d.get("device_id") or d.get("sensor_id") or "?",
            "lat": lat, "lon": lon, "t": t,
            "score": _num(d.get("ae_peak")) or _num(d.get("score")) or 0.0,
            "validator": d.get("validator") or d.get("model_name") or "",
            "det_id": d.get("id") or "",
            "ring": ring,
        })
    rows.sort(key=lambda r: (r["sensor_id"], r["t"]))

    gap = cfg.event_merge_gap_s * 1000.0
    events: list[SensorEvent] = []
    i = 0
    while i < len(rows):
        j = i + 1
        cluster = [rows[i]]
        while j < len(rows) and rows[j]["sensor_id"] == rows[i]["sensor_id"] \
                and rows[j]["t"] - cluster[-1]["t"] <= gap:
            cluster.append(rows[j])
            j += 1
        peak = max(cluster, key=lambda r: r["score"])
        ring = "owa" if any(r["ring"] == "owa" for r in cluster) else "quad"
        events.append(SensorEvent(
            sensor_id=peak["sensor_id"], lat=peak["lat"], lon=peak["lon"],
            t_peak=peak["t"], t_start=cluster[0]["t"], t_end=cluster[-1]["t"],
            peak_score=peak["score"], n_hits=len(cluster),
            validator=peak["validator"],
            det_ids=[r["det_id"] for r in cluster if r["det_id"]],
            ring=ring,
        ))
        i = j
    events.sort(key=lambda e: e.t_peak)
    return events
