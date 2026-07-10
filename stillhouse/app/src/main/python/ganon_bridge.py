"""Chaquopy bridge — runs the REAL GANON v6p (Phantom/Specter science) on-device.

This is "full GANON": the actual `jwehlen-cell/ganon-v4` package + the real
joblib TP/FP models, executed by an embedded CPython (Chaquopy) on the phone —
numerically identical to the cloud validator, no port, no reimplementation. The
Kotlin side ([GanonChaquopyDetector]) calls `init()` once, then `score()` per
window.

Layout (staged by stillhouse/tools/stage_ganon.sh, gitignored):
  <this dir>/ganon_pkg/            the ganon-v4 .py modules + configs + models
                                   (ganon_cli_v4.py, template_matcher.py, …,
                                    ganon_config_8.2s.json, drone_8.2WAV.json,
                                    templates_shaw_drones_2temps.npz, models/…)

detect() takes in-memory PCM16 + sample rate and returns a dict
`{fired, correlation, prob_tp, n_candidates, …}` (verified on desktop). GANON
resamples to 8 kHz internally, so 16 kHz input is accepted (matches the cloud).
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.join(_HERE, "ganon_pkg")

_det = None


def init(detection_config="drone_8.2WAV.json",
         template_bank="templates_shaw_drones_2temps.npz",
         config="ganon_config_8.2s.json"):
    """Load config + detection config + template bank + joblib gate ONCE. Paths
    are resolved inside the staged ganon_pkg dir. Safe to call repeatedly."""
    global _det
    if _det is not None:
        return "already-initialized"
    if _PKG not in sys.path:
        sys.path.insert(0, _PKG)
    from ganon_cli_v4 import GanonDetector  # noqa: E402 — path set above
    _det = GanonDetector(
        config=os.path.join(_PKG, config),
        detection_config=os.path.join(_PKG, detection_config),
        template_bank=os.path.join(_PKG, template_bank),
        module_root=_PKG,
    )
    return "initialized"


def score(pcm_bytes, sample_rate):
    """Score one window. `pcm_bytes` is int16 little-endian bytes from Kotlin.
    Returns a flat list [fired(0/1), correlation, prob_tp(-1 if None), n_candidates]
    — a plain list crosses the Chaquopy boundary cleanly."""
    import numpy as np
    if _det is None:
        init()
    pcm = np.frombuffer(pcm_bytes, dtype="<i2")
    res = _det.detect(pcm, int(sample_rate))
    corr = res.get("correlation")
    prob = res.get("prob_tp")
    return [
        1.0 if res.get("fired") else 0.0,
        float(corr) if corr is not None else 0.0,
        float(prob) if prob is not None else -1.0,
        float(res.get("n_candidates") or 0),
    ]
