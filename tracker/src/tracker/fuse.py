"""Orchestration: detections -> confirmed Tracks.

    eventize -> build_chains -> confirm (FP kill) -> robust path fit
             -> inbound/fences features -> classify -> Track artifact
"""

from __future__ import annotations

import math

from .associate import build_chains, confirm, refuted_by_silence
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
              velocity_enu: tuple[float, float], floor_m: float = 500.0,
              n_points: int = 36) -> list:
    """The track's uncertainty region: an ellipse elongated along the motion
    direction. Each hit constrains the object to within ~uncertainty of that
    sensor, and for a near-straight track the constraints must ALL hold, so the
    cross-track width is the INTERSECTION of the per-sensor bands — not the
    union. (The union drew a corridor that swallowed sensors which never fired;
    silence there already ruled that space out.) More sensors → narrower."""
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
    mid = (hi + lo) / 2.0
    # Cross-track: a straight track at offset δ from the fitted line satisfies
    # sensor i iff |c_i - δ| <= u_i  →  δ ∈ ∩[c_i - u_i, c_i + u_i].
    c_lo = max(c - u for c, u in zip(crosses, us))
    c_hi = min(c + u for c, u in zip(crosses, us))
    if c_lo > c_hi:
        # inconsistent bands (curved path / stale event) — fall back to the
        # spread of the sensor offsets themselves
        c_mid = sum(crosses) / len(crosses)
        half = max(abs(c - c_mid) for c in crosses)
        c_lo, c_hi = c_mid - half, c_mid + half
    b_semi = max((c_hi - c_lo) / 2.0, floor_m)
    c_off = (c_hi + c_lo) / 2.0                # band centre, off the fit line
    cx = mid * ux - c_off * uy
    cy = mid * uy + c_off * ux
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
    # Ring is the strongest class prior: a quad-ring track is a commercial
    # (DJI-class) drone — its detections already passed GANON validation, so it
    # is NOT run through the OWA-vs-car fixed-wing discriminator (which is a
    # substitute for validation on the validator-less OWA ring).
    ring = "owa" if any(e.ring == "owa" for e in fit.inliers) else "quad"
    cls, conf, feats = classify(fit, inbound, fences, cfg, ring=ring)

    def _radius(e) -> float:
        default = (cfg.owa_detect_radius_m if e.ring == "owa"
                   else cfg.quad_detect_radius_m)
        return topo.radius_for(e.sensor_id, default) if topo else default

    def _uncertainty(e) -> float:
        """Dwell narrows a hit's uncertainty: hearing the object for time T at
        speed v means a chord of ~T*v through the sensor's radius-r circle, so
        the closest approach was <= sqrt(r² - (Tv/2)²). A long dwell means it
        passed near the sensor; a single fire means it clipped the edge (still
        ~r). Slop covers the 30 s fire-cadence quantisation of the dwell."""
        r = _radius(e)
        speed = max(fit.speed_mps, 0.0)
        half_chord = 0.5 * max(0.0, (e.t_end - e.t_start) / 1000.0) * speed
        d_ca_max = math.sqrt(max(0.0, r * r - half_chord * half_chord))
        slop = 15.0 * speed + 250.0
        return min(r, max(cfg.corridor_floor_m, d_ca_max + slop))

    path = [
        Vertex(lat=e.lat, lon=e.lon, t_ms=e.t_peak, uncertainty_m=_uncertainty(e))
        for e in fit.inliers
    ]
    members = [d for e in fit.inliers for d in (e.det_ids or [e.sensor_id])]
    updated = max((e.t_peak for e in fit.inliers), default=0)
    corridor = _corridor(path, fit.ref, fit.velocity_enu, cfg.corridor_floor_m)

    return Track(
        track_id=tid, site=site, cls=cls, confidence=conf, path=path,
        speed_mps=fit.speed_mps, heading_deg=fit.heading_deg,
        velocity_enu=fit.velocity_enu, members=members, corridor=corridor,
        fences_crossed=fences,
        n_sensors=len(sensor_ids), features=feats,
        state=TrackState.CONFIRMED, updated_ms=updated,
    )


def fuse(detections: list[dict], topo: SiteTopology | None = None,
         cfg: TrackerConfig | None = None, site: str = "",
         field: list[dict] | None = None) -> list[Track]:
    """Fuse a batch of detections into Tracks. >= min_sensors distinct sensors
    -> CONFIRMED. A 2-sensor chain publishes as TENTATIVE (an analyst hint, not
    truth) unless refuted by negative evidence — its path crossing a healthy
    silent sensor in `field`. Isolated / incoherent detections produce no
    track."""
    cfg = cfg or TrackerConfig()
    topo = topo if topo is not None else EMPTY
    site = site or topo.site

    def _status(evs) -> TrackState | None:
        if confirm(evs, topo, cfg):
            return TrackState.CONFIRMED
        if (len({e.sensor_id for e in evs}) >= cfg.min_sensors_hint
                and not refuted_by_silence(evs, field, cfg)):
            return TrackState.TENTATIVE
        return None

    events = eventize(detections, cfg)
    tracks: list[Track] = []
    for idx, chain in enumerate(build_chains(events, cfg)):
        if _status(chain) is None:
            continue
        fit = fit_path(chain, cfg)
        # a chain can lose sensors to outlier removal — re-check on the inliers
        state = _status(fit.inliers)
        if state is None:
            continue
        tid = f"trk-{site or 'x'}-{chain[0].t_peak}-{idx}"
        tr = _track_from(chain, fit, topo, cfg, site, tid)
        if state is TrackState.TENTATIVE:
            tr.state = TrackState.TENTATIVE
            tr.confidence = round(tr.confidence * cfg.hint_confidence_scale, 3)
        tracks.append(tr)

    # Greedy chaining can leave a 2-sensor FRAGMENT of an object that already
    # confirmed (leftover events seed a second chain). A hint that overlaps a
    # confirmed track in time is almost certainly that same object — drop it;
    # the analyst's eye is already on the confirmed corridor.
    spans = [(t.path[0].t_ms, t.path[-1].t_ms) for t in tracks
             if t.state is TrackState.CONFIRMED and t.path]
    if spans:
        margin = 300_000
        def _overlaps(t):
            lo, hi = t.path[0].t_ms, t.path[-1].t_ms
            return any(lo <= s_hi + margin and hi >= s_lo - margin
                       for s_lo, s_hi in spans)
        tracks = [t for t in tracks
                  if t.state is TrackState.CONFIRMED or not _overlaps(t)]
    return tracks
