"""GANON v4 validator backend — warm, in-process GanonDetector.

ganon-v4 (jwehlen-cell/ganon-v4) ships a warm, reusable ``GanonDetector`` that
loads the GANON config + template bank + RandomForest TP/FP model ONCE and scores
clips in-process via ``detect(pcm16, sr) -> {fired, correlation, prob_tp, ...}``.
~0.1 s warm per candidate (vs ~1.3 s for the old spawn-the-CLI path); the model
is cached across calls. A clip ``fired`` iff a candidate survives the detection
thresholds AND the always-on TP/FP gate (``tp_model_threshold``) — exactly our
confirm condition. Set GANON_MATCH_DTYPE=float64 to reproduce original numerics.
"""

from __future__ import annotations

import logging
import os
import sys

import numpy as np

from .backends import ValidationResult

log = logging.getLogger("validator.ganon_v4")

# GANON candidate attributes worth persisting alongside the correlation score.
# (The bulky per-detection lists — candidates / outside_summary_detections — are
# deliberately excluded to keep the Cosmos doc small; the counts are kept.)
_CAND_ATTRS = (
    "chunk_idx", "start_seconds", "end_seconds", "min_freq", "max_freq",
    "correlation", "station", "network", "channel", "platform",
    "prob_tp", "prob_tp_stage1", "prob_tp_stage2",
    "summary_raw_detection_count", "car_band_overlapping_detection_count",
    "outside_summary_below_car_filter_freq_max_hz_count",
)


def _json_safe(v):
    """Coerce numpy scalars / nested containers to JSON-serializable python types
    so the Cosmos SDK can upsert the GANON Features blob (numpy floats else raise)."""
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, dict):
        return {str(k): _json_safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_json_safe(x) for x in v]
    item = getattr(v, "item", None)          # numpy scalar -> python scalar
    if callable(item):
        try:
            return v.item()
        except Exception:  # noqa: BLE001
            return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _ganon_extra(r: dict, cand, n_cands: int) -> dict:
    """Build the structured GANON payload for the winning candidate."""
    extra = {"fired": bool(r.get("fired")), "n_candidates": int(n_cands)}
    if cand is not None:
        for attr in _CAND_ATTRS:
            val = getattr(cand, attr, None)
            if val is not None:
                extra[attr] = _json_safe(val)
        feats = getattr(cand, "features", None)
        if isinstance(feats, dict) and feats:
            extra["features"] = _json_safe(feats)
    elif r.get("prob_tp") is not None:
        extra["prob_tp"] = _json_safe(r.get("prob_tp"))
    return extra


class GanonV4Validator:
    def __init__(self, pkg_root: str, config: str, detection_config: str,
                 template_bank: str, name: str = "ganon-v6p") -> None:
        # Stamped onto each detection's `validator` field so the dashboard shows
        # which GANON confirmed it (env GANON_V4_NAME, default ganon-v6p --
        # "Phantom": v6 detection science with the chunked-path STFT pad-trim).
        self.name = name
        if not os.path.isdir(pkg_root):
            raise RuntimeError(f"GANON v4 package root not found: {pkg_root}")
        if pkg_root not in sys.path:
            sys.path.insert(0, pkg_root)
        from ganon_cli_v4 import GanonDetector

        def _abs(p: str) -> str:
            return p if os.path.isabs(p) else os.path.join(pkg_root, p)

        # Loads bank + config ONCE (the TP/FP model loads lazily on first detect).
        self._det = GanonDetector(
            config=_abs(config),
            detection_config=_abs(detection_config),
            template_bank=_abs(template_bank),
            module_root=pkg_root,
        )
        # Warm the lazily-loaded RandomForest now so the first real candidate
        # isn't slow (best-effort — a too-short warmup clip just no-ops).
        try:
            self._det.detect(np.zeros(8000, dtype=np.int16), 8000)
        except Exception as e:  # noqa: BLE001
            log.warning("GanonV4 warmup skipped: %s", e)
        log.info("GanonV4 validator (warm in-process): root=%s", pkg_root)

    def validate(self, pcm16: np.ndarray, sample_rate: int) -> ValidationResult:
        if pcm16.size < sample_rate // 10:
            return ValidationResult(False, 0.0, "too_short", self.name)
        try:
            r = self._det.detect(np.asarray(pcm16), int(sample_rate))
        except Exception as e:  # noqa: BLE001 — never let a bad clip kill the cascade
            log.warning("GanonV4 detect failed: %s", e)
            return ValidationResult(False, 0.0, f"ganon_v4_error:{type(e).__name__}", self.name)
        # The cascade carries TWO stage probs per candidate (prob_tp_stage1/2);
        # surface BOTH in detail. They exist only when a correlation peak yielded a
        # candidate — corr=0 (no peak) => "(no-candidate)", the HGB stages never run.
        cands = r.get("candidates") or []
        cand = next((k for k in cands if getattr(k, "prob_tp", None) is not None),
                    cands[0] if cands else None)
        if cand is not None:
            s1 = getattr(cand, "prob_tp_stage1", None)
            s2 = getattr(cand, "prob_tp_stage2", None)
            detail = "%s s1=%s s2=%s n_cand=%d" % (
                self.name,
                ("%.4f" % s1) if s1 is not None else "NA",
                ("%.4f" % s2) if s2 is not None else "NA",
                len(cands))
        else:
            detail = self.name + " (no-candidate)"
        try:
            extra = _ganon_extra(r, cand, len(cands))
        except Exception as e:  # noqa: BLE001 — extra data is best-effort; never block a confirm
            log.warning("GanonV4 extra build failed: %s", e)
            extra = {}
        return ValidationResult(bool(r.get("fired")), float(r.get("correlation") or 0.0),
                                detail, self.name, extra)
