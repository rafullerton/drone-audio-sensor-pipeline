"""Classify a fitted track as OWA / car / uncertain.

Speed bands for cars and OWA overlap, so speed alone can't separate them. The
discriminators (per the brief) are:
  * straightness   — an OWA inbound is ~straight; a car follows road geometry.
  * inbound        — an OWA heads toward the protected point across the fences;
                     a car typically passes tangentially (needs topology).
  * speed steadiness (speed_cv) — a car brakes/turns (variable); an OWA holds a
                     cruise ("repetitive/steady speed" is the tell).
  * speed band     — a weak prior each way.

Transparent additive scoring (not ML) so every call is auditable and tunable.
A road-network prior ("a car is unlikely off-road") sharpens this materially and
is a later phase; v1 leans on shape + steadiness.
"""

from __future__ import annotations

from .config import TrackerConfig
from .path import PathFit


def classify(fit: PathFit, inbound: bool | None, fences_crossed: int,
             cfg: TrackerConfig, ring: str = "owa") -> tuple[str, float, dict]:
    speed = fit.speed_mps
    n = len(fit.inliers)

    # Quad ring = commercial (DJI-class) drone, already confirmed drone audio by
    # the GANON validator before it became a detection. The owa/car geometric
    # discriminator does NOT apply — it exists to substitute for a validator on
    # the OWA ring. So a quad-ring track is simply "quad" (a hovering quad at
    # 1 m/s must never read as a "Shahed at 1 m/s", nor a maneuvering one as a
    # "car"). Confidence uses the same sensor/fit formula as below.
    if ring == "quad":
        conf = 0.35 + 0.08 * min(n, 6)
        if fences_crossed >= cfg.min_fences:
            conf += 0.15
        if fit.residual_m <= cfg.fit_inlier_margin_m * 0.5:
            conf += 0.1
        return "quad", max(0.0, min(1.0, conf)), {
            "speed_mps": round(speed, 2), "straightness": round(fit.straightness, 3),
            "speed_cv": round(fit.speed_cv, 3), "residual_m": round(fit.residual_m, 1),
            "n_sensors": n, "fences_crossed": fences_crossed, "inbound": inbound,
            "ring": "quad",
        }

    straight = fit.straightness >= cfg.straight_owa
    in_drone_band = cfg.drone_speed_lo <= speed <= cfg.drone_speed_hi
    in_car_band = cfg.car_speed_lo <= speed <= cfg.car_speed_hi
    steady = fit.speed_cv <= cfg.speed_cv_car

    owa, car = 0.0, 0.0
    if n < 3:
        # Two events make shape degenerate: any 2 points are perfectly
        # "straight" with zero speed variance, so geometry tells are
        # meaningless — classify on speed alone. Above the car ceiling is
        # unambiguously airborne; inside the car/quad overlap stays honest
        # ("uncertain" — the analyst sees a hint at road speed).
        if speed > cfg.car_speed_hi:
            owa += 1.2
        elif speed < cfg.drone_speed_lo:
            car += 0.3
            owa += 0.3
        else:
            car += 0.3
            owa += 0.3
        if inbound is True:
            owa += 0.7
        elif inbound is False:
            car += 0.3
    else:
        # geometry: straight -> OWA, winding -> car
        if straight:
            owa += 1.0
        else:
            car += 1.0
        # inbound toward the base (only when topology gives us a protected point)
        if inbound is True:
            owa += 0.7
        elif inbound is False:
            car += 0.3
        # speed steadiness
        if steady:
            owa += 0.3
        else:
            car += 0.4
        # speed band priors
        if in_drone_band:
            owa += 0.5
        if in_car_band and not straight:
            car += 0.5

    margin = 0.6
    if owa - car >= margin:
        cls = "owa"
    elif car - owa >= margin:
        cls = "car"
    else:
        cls = "uncertain"

    # confidence: more sensors + more fences + tighter fit = more trust
    conf = 0.35 + 0.08 * min(n, 6)
    if fences_crossed >= cfg.min_fences:
        conf += 0.15
    if fit.residual_m <= cfg.fit_inlier_margin_m * 0.5:
        conf += 0.1
    conf = max(0.0, min(1.0, conf))

    feats = {
        "speed_mps": round(speed, 2), "straightness": round(fit.straightness, 3),
        "speed_cv": round(fit.speed_cv, 3), "residual_m": round(fit.residual_m, 1),
        "n_sensors": n, "fences_crossed": fences_crossed, "inbound": inbound,
        "owa_score": round(owa, 2), "car_score": round(car, 2),
    }
    return cls, conf, feats
