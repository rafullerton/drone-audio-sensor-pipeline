"""Chaquopy bridge — runs the REAL GANON v6p (Phantom/Specter science) on-device.

The actual `jwehlen-cell/ganon-v4` matcher, executed by embedded CPython
(Chaquopy) — numerically identical to the cloud validator, no port. The TP/FP
gate is swapped for a pure-numpy RandomForest evaluator ([ganon_gate_np]) that is
bit-identical to sklearn, because Chaquopy has neither sklearn 1.8.0 nor
onnxruntime (see _install_numpy_gate). The Kotlin side ([GanonChaquopyDetector])
calls `init()` once, then `score()` per window.

Layout (staged by stillhouse/tools/stage_ganon.sh, gitignored):
  <this dir>/ganon_pkg/            ganon-v4 .py modules + configs + template bank
                                   + gate_rf.npz (numpy gate, from export_gate.py)

detect() takes in-memory PCM16 + sample rate and returns a dict
`{fired, correlation, prob_tp, n_candidates, …}` (verified on desktop). GANON
resamples to 8 kHz internally, so 16 kHz input is accepted (matches the cloud).
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_PKG = os.path.join(_HERE, "ganon_pkg")

_det = None
# The currently-loaded GANON config identity — reported to the admin via SoH
# (config_info) so a Phase 3 push can be verified per phone. `source` is "baked-in"
# until a pushed config successfully loads, then "pushed"; config_version gates reloads.
_config = {
    "config_version": 0,
    "config": "ganon_config_8.2s.json",
    "detection_config": "cascade_SF_drone_8.2WAV_stage10.0_stage20.0.json",
    "template_bank": "templates_shaw_drones_2temps.npz",
    "source": "baked-in",
}


def _resolve(path):
    """A pushed config may live at an ABSOLUTE path (downloaded to the app's
    writable dir — the bundled ganon_pkg in the APK assets is read-only); a baked
    name resolves inside ganon_pkg."""
    return path if os.path.isabs(path) else os.path.join(_PKG, path)


def _build(config, detection_config, template_bank):
    """Construct a GanonDetector from the given config/template (absolute paths or
    ganon_pkg-relative names). Shared by init() and reload()."""
    if _PKG not in sys.path:
        sys.path.insert(0, _PKG)
    _numpy_pickle_compat()
    _install_numpy_gate()
    from ganon_cli_v4 import GanonDetector  # noqa: E402 — path set above
    return GanonDetector(
        config=_resolve(config),
        detection_config=_resolve(detection_config),
        template_bank=_resolve(template_bank),
        module_root=_PKG,
    )


def _numpy_pickle_compat():
    """Load numpy-2.x-pickled arrays under the device's numpy 1.x.

    The template bank .npz stores object arrays (`names`, `arrays`) pickled on a
    desktop numpy 2.x, whose pickles reference the module `numpy._core`. Chaquopy
    ships numpy 1.x, where that module is `numpy.core`. Alias the 2.x names to the
    1.x modules so np.load(allow_pickle=True) resolves them. No-op on numpy 2.x."""
    import sys as _sys
    import numpy
    if hasattr(numpy, "_core"):
        return
    import numpy.core as _core
    _sys.modules.setdefault("numpy._core", _core)
    for sub in ("multiarray", "numeric", "umath", "_multiarray_umath",
                "overrides", "_exceptions", "fromnumeric"):
        mod = getattr(_core, sub, None)
        if mod is not None:
            _sys.modules.setdefault("numpy._core." + sub, mod)


def _install_numpy_gate():
    """Swap GANON's sklearn TP/FP gate for the pure-numpy evaluator.

    Chaquopy has neither scikit-learn 1.8.0 (the pickle version) nor onnxruntime,
    so we monkeypatch ganon-v4's `joblib.load` for the gate path to return a
    bundle whose estimator is [ganon_gate_np.NumpyRandomForestGate] (validated
    bit-identical to sklearn). Nothing else in the detect path uses sklearn/joblib
    (both are guarded imports), so the device needs NEITHER."""
    import types
    from ganon_gate_np import NumpyRandomForestGate
    import ganon_cli_v4 as gc
    gate = NumpyRandomForestGate(os.path.join(_PKG, "gate_rf.npz"))
    bundle = {"estimator": gate, "feature_names": gate.feature_names,
              "model_name": "numpy-rf-gate", "use_grid_search": False}
    real_load = getattr(gc.joblib, "load", None)

    def patched_load(path, *a, **k):
        p = str(path)
        if p.endswith(".joblib") and "tp_fp_model" in p:
            return bundle
        if real_load is None:
            raise RuntimeError(f"joblib unavailable and non-gate load requested: {p}")
        return real_load(path, *a, **k)

    if gc.joblib is None:                       # device: joblib not installed
        gc.joblib = types.SimpleNamespace(load=patched_load)
    else:
        gc.joblib.load = patched_load


def init(detection_config="cascade_SF_drone_8.2WAV_stage10.0_stage20.0.json",
         template_bank="templates_shaw_drones_2temps.npz",
         config="ganon_config_8.2s.json"):
    """Load config + detection config + template bank ONCE (the baked-in config),
    and install the numpy gate. Paths resolve inside the staged ganon_pkg dir.
    Idempotent — a Phase 3 push uses reload() to swap config after init."""
    global _det
    if _det is not None:
        return "already-initialized"
    _det = _build(config, detection_config, template_bank)
    return "initialized"


def reload(detection_config, template_bank, config="", config_version=0):
    """Phase 3: swap in a PUSHED GANON config/template bank. Builds the new
    detector FIRST and only replaces the running one on success, so a bad push
    (missing/corrupt template, unreadable config) raises WITHOUT touching the live
    detector — the phone keeps running its current config (baked-in fallback).
    Absolute paths are honored (pushed templates live in the app's writable dir);
    bare names resolve inside ganon_pkg. Returns "reloaded" or raises."""
    global _det
    cfg = config or _config.get("config") or "ganon_config_8.2s.json"
    new_det = _build(cfg, detection_config, template_bank)   # raises here on failure -> _det untouched
    _det = new_det
    _config.update(config=cfg, detection_config=detection_config,
                   template_bank=template_bank, config_version=int(config_version),
                   source="pushed")
    return "reloaded"


def config_info():
    """The currently-loaded GANON config identity, as a JSON string (crosses the
    Chaquopy boundary cleanly). The Kotlin side surfaces it in SoH so the admin can
    confirm which config a phone is actually running (and whether a push landed)."""
    import json
    return json.dumps(_config)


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
