"""Robust path fit for a confirmed chain of sensor events.

The object passed within each sensor's acoustic radius at that event's peak time,
so the sensor position is the best point estimate of where it was then. We fit a
constant-velocity (CV) line to those space-time points by least squares, then
greedily drop the single worst-fitting event (a stray false positive swept into
the chain) until every remaining event is within the inlier margin or we hit
min_sensors. That is the "best guess on the path even with errors".

CV is a first approximation: a real OWA inbound is ~straight so it fits tightly
(low residual, high straightness); a car following roads is curved so a single
line fits poorly (higher residual, lower straightness) — which is itself a
useful car/OWA signal. Piecewise/spline + Kalman smoothing is a later phase.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from .config import TrackerConfig
from .events import SensorEvent
from .geo import to_enu


@dataclass
class PathFit:
    inliers: list[SensorEvent]      # events kept, in time order
    outliers: list[SensorEvent]     # events dropped as not fitting the path
    velocity_enu: tuple[float, float]  # (east, north) m/s
    speed_mps: float
    heading_deg: float
    straightness: float             # endpoint distance / summed segment length (1 = straight)
    speed_cv: float                 # coeff. of variation of segment speeds (steadiness)
    residual_m: float               # RMS distance of inliers from the fitted line
    ref: tuple[float, float]        # ENU reference (lat, lon)


def _fit_cv(xy: np.ndarray, t_s: np.ndarray):
    """LS constant-velocity fit; returns (velocity(2,), residual_per_point(n,))."""
    tr = t_s - t_s.min()
    # x(t)=ax*tr+bx, y(t)=ay*tr+by  (degenerate if all times equal)
    if np.ptp(tr) == 0:
        pred = np.repeat(xy.mean(axis=0)[None, :], len(xy), axis=0)
        return np.zeros(2), np.linalg.norm(xy - pred, axis=1)
    ax, bx = np.polyfit(tr, xy[:, 0], 1)
    ay, by = np.polyfit(tr, xy[:, 1], 1)
    pred = np.column_stack([ax * tr + bx, ay * tr + by])
    resid = np.linalg.norm(xy - pred, axis=1)
    return np.array([ax, ay]), resid


def fit_path(events: list[SensorEvent], cfg: TrackerConfig) -> PathFit:
    evs = sorted(events, key=lambda e: e.t_peak)
    ref = (evs[0].lat, evs[0].lon)
    dropped: list[SensorEvent] = []

    def _margin(e) -> float:
        # A residual within the event's acoustic radius is CONSISTENT with a
        # real pass (the sensor heard it from that far) — never an outlier.
        r = cfg.owa_detect_radius_m if e.ring == "owa" else cfg.quad_detect_radius_m
        return max(cfg.fit_inlier_margin_m, r)

    while True:
        xy = np.array([to_enu(e.lat, e.lon, *ref) for e in evs])
        t_s = np.array([e.t_peak for e in evs], dtype=float) / 1000.0
        vel, resid = _fit_cv(xy, t_s)
        worst = int(resid.argmax())
        if resid[worst] > _margin(evs[worst]) and len(evs) > cfg.min_sensors:
            dropped.append(evs.pop(worst))
            continue
        break

    # kinematics on the kept inliers (already time-ordered)
    order = sorted(range(len(evs)), key=lambda k: evs[k].t_peak)
    ev_ord = [evs[k] for k in order]
    xy_ord = np.array([to_enu(e.lat, e.lon, *ref) for e in ev_ord])
    speed = float(np.hypot(*vel))
    heading = (np.degrees(np.arctan2(vel[0], vel[1])) + 360.0) % 360.0  # bearing from N

    seglen = np.linalg.norm(np.diff(xy_ord, axis=0), axis=1) if len(xy_ord) > 1 else np.array([])
    path_len = float(seglen.sum())
    endp = float(np.linalg.norm(xy_ord[-1] - xy_ord[0])) if len(xy_ord) > 1 else 0.0
    straightness = (endp / path_len) if path_len > 0 else 1.0

    # segment speeds -> steadiness (car stops/starts => high CV; drone cruise => low)
    seg_speeds = []
    for k, (a, b) in enumerate(zip(ev_ord, ev_ord[1:])):
        dt = (b.t_peak - a.t_peak) / 1000.0
        if dt > 0:
            seg_speeds.append(seglen[k] / dt)
    if seg_speeds:
        m = float(np.mean(seg_speeds))
        speed_cv = float(np.std(seg_speeds) / m) if m > 0 else 0.0
    else:
        speed_cv = 0.0

    return PathFit(
        inliers=ev_ord, outliers=dropped, velocity_enu=(float(vel[0]), float(vel[1])),
        speed_mps=speed, heading_deg=float(heading), straightness=float(straightness),
        speed_cv=speed_cv, residual_m=float(np.sqrt((resid ** 2).mean())), ref=ref,
    )
