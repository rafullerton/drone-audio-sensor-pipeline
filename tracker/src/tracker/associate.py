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

from .config import TrackerConfig
from .events import SensorEvent
from .geo import haversine
from .topology import SiteTopology


def _speed_mps(a: SensorEvent, b: SensorEvent) -> float:
    dt = (b.t_peak - a.t_peak) / 1000.0
    if dt <= 0:
        return float("inf")
    return haversine(a.lat, a.lon, b.lat, b.lon) / dt


def _gate(a: SensorEvent, b: SensorEvent, cfg: TrackerConfig) -> bool:
    if b.sensor_id == a.sensor_id:
        return False
    dt = (b.t_peak - a.t_peak) / 1000.0
    if dt <= 0 or dt > cfg.max_link_gap_s:
        return False
    v = _speed_mps(a, b)
    return cfg.speed_min_mps <= v <= cfg.speed_max_mps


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
