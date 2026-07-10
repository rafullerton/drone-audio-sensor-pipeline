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
    # (peak-SNR time ~ closest approach).
    event_merge_gap_s: float = _f("TRACKER_EVENT_MERGE_GAP_S", 8.0)
    # Acoustic range fallback when a sensor has no per-node radius in topology.
    # Loud OWA airframes are audible from KILOMETRES away — a hit only places the
    # object inside a km-scale ball, so this drives the corridor width and the
    # fit tolerance below.
    default_detect_radius_m: float = _f("TRACKER_DETECT_RADIUS_M", 2000.0)

    # ── Association gating ───────────────────────────────────────────────────
    # A link between two sensor events is allowed only if the implied ground
    # speed is physically plausible for ANY tracked object, and they are within
    # a max time gap. This is what rejects "teleport" false positives.
    speed_min_mps: float = _f("TRACKER_SPEED_MIN_MPS", 2.0)
    speed_max_mps: float = _f("TRACKER_SPEED_MAX_MPS", 70.0)
    max_link_gap_s: float = _f("TRACKER_MAX_LINK_GAP_S", 120.0)

    # ── Confirmation (the false-positive kill) ───────────────────────────────
    # A track is only "real" once it crosses enough distinct sensors and (when a
    # fence topology is defined) enough fences. Isolated hits stay tentative.
    min_sensors: int = _i("TRACKER_MIN_SENSORS", 3)
    min_fences: int = _i("TRACKER_MIN_FENCES", 2)

    # ── Classification (car vs OWA) — speed bands, m/s ───────────────────────
    # Bands overlap on purpose: speed alone can't separate them, so geometry
    # (straightness / off-road / inbound) and speed steadiness decide. Road
    # prior is a later phase; v1 is speed + shape only.
    drone_speed_lo: float = _f("TRACKER_DRONE_SPEED_LO", 15.0)
    drone_speed_hi: float = _f("TRACKER_DRONE_SPEED_HI", 60.0)
    car_speed_lo: float = _f("TRACKER_CAR_SPEED_LO", 5.0)
    car_speed_hi: float = _f("TRACKER_CAR_SPEED_HI", 40.0)
    # straightness (endpoint / path length) at/above this reads as drone-like
    straight_owa: float = _f("TRACKER_STRAIGHT_OWA", 0.85)
    # segment-speed coefficient of variation above this reads as road-like
    speed_cv_car: float = _f("TRACKER_SPEED_CV_CAR", 0.5)

    # ── Robust path fit ──────────────────────────────────────────────────────
    # Greedy outlier removal: drop the worst-fitting event beyond this residual
    # (a stray FP inside a real track) until the fit is clean or we hit
    # min_sensors. "Best guess even with errors." Must be of the same order as
    # the acoustic radius — a hit 1-2 km off the fitted line is CONSISTENT with
    # a real pass (the sensor heard it from that far), not an outlier.
    fit_inlier_margin_m: float = _f("TRACKER_FIT_MARGIN_M", 2000.0)
