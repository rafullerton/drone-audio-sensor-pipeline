"""Tracker tuning knobs. Env-overridable so the same engine runs in the replay
CLI, tests, and (later) the live service. Defaults are starting points — they
WILL need per-site tuning against real data before anything is trusted."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _i(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass
class TrackerConfig:
    # ── Clock basis ──────────────────────────────────────────────────────────
    # Cross-sensor speed needs a COMMON clock. Which detection time field is
    # trustworthy depends on the feed (see README): GPS-time-disciplined OWA
    # sensor hardware -> captured_ms; live phones -> received_ms (skew-free
    # server clock). Set per deployment; fallbacks cover missing fields.
    clock_field: str = os.environ.get("TRACKER_CLOCK_FIELD", "captured_ms")
    clock_fallbacks: tuple = ("captured_ms", "received_ms", "confirmed_ms")

    # ── Eventization ─────────────────────────────────────────────────────────
    # Collapse repeated hits from the SAME sensor within this gap into one event
    # (peak-SNR time ~ closest approach). Must exceed the detector's per-device
    # suppression window (30 s as of 2026-07-11) or every re-fire during one
    # pass becomes its own event at the same position and seeds duplicate
    # chains. 45 s = suppression + margin; separate passes stay distinct.
    event_merge_gap_s: float = _f("TRACKER_EVENT_MERGE_GAP_S", 45.0)
    # Acoustic range by detection ring — drives corridor width and the fit
    # tolerance.  Per-sensor topology overrides these defaults.
    # Quad (commercial DJI-class): sensors hear them at ~300 m.
    # OWA (Shahed / fixed-wing): large airframe, audible at ~10 km (was 5 km;
    # raised 2026-07-11).
    quad_detect_radius_m: float = _f("TRACKER_QUAD_RADIUS_M", 300.0)
    owa_detect_radius_m:  float = _f("TRACKER_OWA_RADIUS_M",  10000.0)
    # Legacy single-value fallback; keep for topology.radius_for() callers that
    # don't have ring info and for the fit inlier margin.
    default_detect_radius_m: float = _f("TRACKER_DETECT_RADIUS_M", 2000.0)

    # ── Association gating ───────────────────────────────────────────────────
    # A link between two sensor events is allowed only if the implied ground
    # speed is physically plausible for ANY tracked object, and they are within
    # a max time gap. This is what rejects "teleport" false positives.
    speed_min_mps: float = _f("TRACKER_SPEED_MIN_MPS", 2.0)
    speed_max_mps: float = _f("TRACKER_SPEED_MAX_MPS", 70.0)
    # OWA links allow jet-powered variants (Shahed-238 ≈ 125-165 m/s); anything
    # this fast is airborne, so the higher ceiling costs no car/drone confusion.
    speed_max_owa_mps: float = _f("TRACKER_SPEED_MAX_OWA_MPS", 200.0)
    max_link_gap_s: float = _f("TRACKER_MAX_LINK_GAP_S", 120.0)
    # OWA sensors sit 10-25 km apart; a legitimate pass between two of them
    # takes minutes — and a GROUND mover (car at 25 m/s over 17 km) up to
    # ~20 min. Links where EITHER end is an owa-ring event use this gap; the
    # FP burden sits with confirmation + negative evidence, not this window.
    max_link_gap_owa_s: float = _f("TRACKER_MAX_LINK_GAP_OWA_S", 1200.0)

    # ── Confirmation (the false-positive kill) ───────────────────────────────
    # A track is only "real" once it crosses enough distinct sensors and (when a
    # fence topology is defined) enough fences. Isolated hits stay tentative.
    min_sensors: int = _i("TRACKER_MIN_SENSORS", 3)
    min_fences: int = _i("TRACKER_MIN_FENCES", 2)

    # ── 2-sensor "possible" tracks (analyst hints, not truth) ────────────────
    # Sparse fields often give only two sensor hits for a real pass. A 2-sensor
    # chain publishes as a TENTATIVE track UNLESS its direct path runs deep
    # through the radius of a HEALTHY sensor that stayed silent — an
    # impossible/improbable skip, i.e. probably two unrelated false positives.
    min_sensors_hint: int = _i("TRACKER_MIN_SENSORS_HINT", 2)
    # Fraction of a silent sensor's radius the path must penetrate to refute.
    # 0.5 = the direct path went half-way into coverage and nothing fired.
    neg_evidence_factor: float = _f("TRACKER_NEG_FACTOR", 0.5)
    # Only sensors heard from this recently can refute (a dead sensor proves
    # nothing by its silence).
    field_stale_s: float = _f("TRACKER_FIELD_STALE_S", 1800.0)
    # Confidence multiplier applied to tentative (hint) tracks.
    hint_confidence_scale: float = _f("TRACKER_HINT_CONF_SCALE", 0.6)

    # ── Classification (car vs OWA) — speed bands, m/s ───────────────────────
    # Bands overlap on purpose: speed alone can't separate them, so geometry
    # (straightness / off-road / inbound) and speed steadiness decide. Road
    # prior is a later phase; v1 is speed + shape only.
    drone_speed_lo: float = _f("TRACKER_DRONE_SPEED_LO", 15.0)
    # Hi covers jet OWA variants (Shahed-238 ≈ 165 m/s). Cars can't reach the
    # upper band, and the car prior additionally requires a non-straight path,
    # so the wide band costs no car/drone separation.
    drone_speed_hi: float = _f("TRACKER_DRONE_SPEED_HI", 200.0)
    car_speed_lo: float = _f("TRACKER_CAR_SPEED_LO", 5.0)
    car_speed_hi: float = _f("TRACKER_CAR_SPEED_HI", 40.0)
    # straightness (endpoint / path length) at/above this reads as drone-like
    straight_owa: float = _f("TRACKER_STRAIGHT_OWA", 0.85)
    # segment-speed coefficient of variation above this reads as road-like
    speed_cv_car: float = _f("TRACKER_SPEED_CV_CAR", 0.5)

    # ── Corridor ─────────────────────────────────────────────────────────────
    # Minimum corridor half-width. The drawn corridor narrows as constraints
    # accumulate (dwell time, multi-sensor intersection) but never below this.
    corridor_floor_m: float = _f("TRACKER_CORRIDOR_FLOOR_M", 500.0)

    # ── Robust path fit ──────────────────────────────────────────────────────
    # Greedy outlier removal: drop the worst-fitting event beyond this residual
    # (a stray FP inside a real track) until the fit is clean or we hit
    # min_sensors. "Best guess even with errors." Must be of the same order as
    # the acoustic radius — a hit 1-2 km off the fitted line is CONSISTENT with
    # a real pass (the sensor heard it from that far), not an outlier.
    fit_inlier_margin_m: float = _f("TRACKER_FIT_MARGIN_M", 2000.0)
