"""Orchestration: detections -> confirmed Tracks.

    eventize -> build_chains -> confirm (FP kill) -> robust path fit
             -> inbound/fences features -> classify -> Track artifact
"""

from __future__ import annotations

import math

from .associate import build_chains, confirm
from .classify import classify
from .config import TrackerConfig
from .events import eventize
from .geo import from_enu, to_enu
from .path import PathFit, fit_path
from .topology import EMPTY, SiteTopology
from .track import Track, TrackState, Vertex


def _inbound(fit: PathFit, topo: SiteTopology) -> bool | None:
    """True if the track ends closer to the protected point than it starts."""
    if topo is None or not topo.has_protected_point or len(fit.inliers) < 2:
        return None
    first, last = fit.inliers[0], fit.inliers[-1]
    r0 = topo.range_to_base_m(first.lat, first.lon)
    r1 = topo.range_to_base_m(last.lat, last.lon)
    if r0 is None or r1 is None:
        return None
    return r1 < r0


def _corridor(path: list[Vertex], ref: tuple[float, float],
              velocity_enu: tuple[float, float], n_points: int = 36) -> list:
    """The track's uncertainty region: an ellipse elongated along the motion
    direction that encloses every vertex plus its acoustic uncertainty. A hit
    only places the object within ~radius of the sensor, so the honest artifact
    is this wide corridor — never a line between sensor positions."""
    pts = [to_enu(v.lat, v.lon, *ref) for v in path]
    us = [v.uncertainty_m for v in path]
    vx, vy = velocity_enu
    norm = math.hypot(vx, vy)
    if norm > 1e-6:
        ux, uy = vx / norm, vy / norm          # unit vector along motion
    else:
        ux, uy = 1.0, 0.0
    # project each vertex onto (along, cross) axes
    alongs = [x * ux + y * uy for x, y in pts]
    crosses = [-x * uy + y * ux for x, y in pts]
    lo = min(a - u for a, u in zip(alongs, us))
    hi = max(a + u for a, u in zip(alongs, us))
    a_semi = max((hi - lo) / 2.0, max(us))
    b_semi = max(abs(c) + u for c, u in zip(crosses, us))
    mid = (hi + lo) / 2.0
    cx, cy = mid * ux, mid * uy               # ellipse centre in ENU
    ring = []
    for k in range(n_points):
        th = 2.0 * math.pi * k / n_points
        ex, ey = a_semi * math.cos(th), b_semi * math.sin(th)
        # rotate into the motion frame and translate to the centre
        x = cx + ex * ux - ey * uy
        y = cy + ex * uy + ey * ux
        ring.append(from_enu(x, y, *ref))
    return ring


def _track_from(chain, fit: PathFit, topo: SiteTopology, cfg: TrackerConfig,
                site: str, tid: str) -> Track:
    sensor_ids = {e.sensor_id for e in fit.inliers}
    fences = len(topo.fences_crossed(sensor_ids)) if (topo and topo.has_fences) else 0
    inbound = _inbound(fit, topo)
    cls, conf, feats = classify(fit, inbound, fences, cfg)

    path = [
        Vertex(lat=e.lat, lon=e.lon, t_ms=e.t_peak,
               uncertainty_m=(topo.radius_for(e.sensor_id, cfg.default_detect_radius_m)
                              if topo else cfg.default_detect_radius_m))
        for e in fit.inliers
    ]
    members = [d for e in fit.inliers for d in (e.det_ids or [e.sensor_id])]
    updated = max((e.t_peak for e in fit.inliers), default=0)
    corridor = _corridor(path, fit.ref, fit.velocity_enu)

    return Track(
        track_id=tid, site=site, cls=cls, confidence=conf, path=path,
        speed_mps=fit.speed_mps, heading_deg=fit.heading_deg,
        velocity_enu=fit.velocity_enu, members=members, corridor=corridor,
        fences_crossed=fences,
        n_sensors=len(sensor_ids), features=feats,
        state=TrackState.CONFIRMED, updated_ms=updated,
    )


def fuse(detections: list[dict], topo: SiteTopology | None = None,
         cfg: TrackerConfig | None = None, site: str = "") -> list[Track]:
    """Fuse a batch of detections into confirmed Tracks. Isolated / incoherent
    detections produce no track (that's the false-positive suppression)."""
    cfg = cfg or TrackerConfig()
    topo = topo if topo is not None else EMPTY
    site = site or topo.site

    events = eventize(detections, cfg)
    tracks: list[Track] = []
    for idx, chain in enumerate(build_chains(events, cfg)):
        if not confirm(chain, topo, cfg):
            continue
        fit = fit_path(chain, cfg)
        # a chain can lose sensors to outlier removal — re-check confirmation
        if not confirm(fit.inliers, topo, cfg):
            continue
        tid = f"trk-{site or 'x'}-{chain[0].t_peak}-{idx}"
        tracks.append(_track_from(chain, fit, topo, cfg, site, tid))
    return tracks
