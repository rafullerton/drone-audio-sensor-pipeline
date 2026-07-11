"""Association: chain sensor events into candidate tracks, then confirm the ones
that actually look like a moving object crossing the grid.

Method (v1): greedy nearest-neighbour forward chaining under a spatiotemporal
gate. A link A->B is allowed only if B is later, a DIFFERENT sensor, within the
max time gap, and the implied ground speed is physically plausible. Among the
candidates the chain extends to whichever keeps the speed most consistent.

This is single-hypothesis and assumes low simultaneous traffic — good enough to
prove the idea; multi-hypothesis (GNN/MHT) association is a later phase when two
objects can be in the grid at once.

CONFIRMATION is the false-positive kill: a chain is only a real track if it
touches >= min_sensors distinct sensors and (when fences are defined)
>= min_fences fences. Isolated or teleporting hits never confirm.
"""

from __future__ import annotations

import math

from .config import TrackerConfig
from .events import SensorEvent
from .geo import haversine
from .topology import SiteTopology


def _speed_mps(a: SensorEvent, b: SensorEvent) -> float:
    dt = (b.t_peak - a.t_peak) / 1000.0
    if dt <= 0:
        return float("inf")
    return haversine(a.lat, a.lon, b.lat, b.lon) / dt


def _radius(e: SensorEvent, cfg: TrackerConfig) -> float:
    return cfg.owa_detect_radius_m if e.ring == "owa" else cfg.quad_detect_radius_m


def _gate(a: SensorEvent, b: SensorEvent, cfg: TrackerConfig) -> bool:
    """An event only places the object SOMEWHERE within the sensor's acoustic
    radius, so the plausible-speed test must use the radius-adjusted bounds:
    the object may have travelled as little as d - rA - rB or as much as
    d + rA + rB between the two hits. Raw sensor-to-sensor speed rejects every
    legitimate OWA link (10 km radii, 10-25 km sensor spacing -> apparent
    'teleports')."""
    if b.sensor_id == a.sensor_id:
        return False
    owa = a.ring == "owa" or b.ring == "owa"
    dt = (b.t_peak - a.t_peak) / 1000.0
    max_gap = cfg.max_link_gap_owa_s if owa else cfg.max_link_gap_s
    if dt <= 0 or dt > max_gap:
        return False
    d = haversine(a.lat, a.lon, b.lat, b.lon)
    slack = _radius(a, cfg) + _radius(b, cfg)
    v_min = max(0.0, d - slack) / dt
    v_max = (d + slack) / dt
    speed_cap = cfg.speed_max_owa_mps if owa else cfg.speed_max_mps
    return v_min <= speed_cap and v_max >= cfg.speed_min_mps


def _chain_mean_speed(chain: list[SensorEvent]) -> float | None:
    if len(chain) < 2:
        return None
    sp = [_speed_mps(chain[k], chain[k + 1]) for k in range(len(chain) - 1)]
    return sum(sp) / len(sp)


def build_chains(events: list[SensorEvent], cfg: TrackerConfig) -> list[list[SensorEvent]]:
    """Greedy forward chaining. Each event joins at most one chain."""
    evs = sorted(events, key=lambda e: e.t_peak)
    used = [False] * len(evs)
    chains: list[list[SensorEvent]] = []
    for i in range(len(evs)):
        if used[i]:
            continue
        chain = [evs[i]]
        used[i] = True
        cur = i
        while True:
            mean = _chain_mean_speed(chain)
            best = None  # (score, index)
            for j in range(cur + 1, len(evs)):
                if used[j] or not _gate(evs[cur], evs[j], cfg):
                    continue
                # prefer the continuation that keeps speed steadiest (or, for a
                # 2-point chain with no mean yet, the soonest plausible hit)
                if mean is None:
                    score = evs[j].t_peak - evs[cur].t_peak
                else:
                    score = abs(_speed_mps(evs[cur], evs[j]) - mean)
                if best is None or score < best[0]:
                    best = (score, j)
            if best is None:
                break
            j = best[1]
            used[j] = True
            chain.append(evs[j])
            cur = j
        chains.append(chain)
    return chains


def confirm(chain: list[SensorEvent], topo: SiteTopology, cfg: TrackerConfig) -> bool:
    """A chain is a real track only if it crosses enough sensors / fences."""
    sensor_ids = {e.sensor_id for e in chain}
    if len(sensor_ids) < cfg.min_sensors:
        return False
    if topo is not None and topo.has_fences:
        if len(topo.fences_crossed(sensor_ids)) < cfg.min_fences:
            return False
    return True


def _seg_dist_m(a: SensorEvent, b: SensorEvent, lat: float, lon: float) -> float:
    """Distance (m) from point (lat, lon) to the segment a->b, equirect approx
    centred on the point."""
    cos_lat = math.cos(math.radians(lat))
    ax = (a.lon - lon) * 111_000.0 * cos_lat
    ay = (a.lat - lat) * 111_000.0
    bx = (b.lon - lon) * 111_000.0 * cos_lat
    by = (b.lat - lat) * 111_000.0
    dx, dy = bx - ax, by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 0:
        return math.hypot(ax, ay)
    t = max(0.0, min(1.0, -(ax * dx + ay * dy) / l2))
    return math.hypot(ax + t * dx, ay + t * dy)


def refuted_by_silence(chain: list[SensorEvent], field: list[dict] | None,
                       cfg: TrackerConfig) -> bool:
    """Negative evidence for sub-threshold chains: True if the chain's direct
    path runs DEEP inside the acoustic radius of a healthy same-site sensor
    that did NOT fire. A real object could not have skipped it, so the chain
    is probably unrelated false positives. `field` = recently-alive sensors
    [{device_id, lat, lon, ring}]; the caller applies the freshness filter.
    (Sim sensor ids are TEST-<real id>; compare with the prefix stripped.)"""
    if not field:
        return False
    heard = {e.sensor_id.removeprefix("TEST-") for e in chain}
    evs = sorted(chain, key=lambda e: e.t_peak)
    for s in field:
        sid = (s.get("device_id") or "").removeprefix("TEST-")
        if not sid or sid in heard:
            continue
        r = (cfg.owa_detect_radius_m if s.get("ring") == "owa"
             else cfg.quad_detect_radius_m)
        limit = r * cfg.neg_evidence_factor
        for a, b in zip(evs, evs[1:]):
            if _seg_dist_m(a, b, float(s["lat"]), float(s["lon"])) < limit:
                return True
    return False
