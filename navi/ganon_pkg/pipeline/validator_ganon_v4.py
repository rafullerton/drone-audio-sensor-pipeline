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
        prob = r.get("prob_tp")
        detail = self.name + (f" prob_tp={prob:.2f}" if prob is not None else "")
        return ValidationResult(bool(r.get("fired")), float(r.get("correlation") or 0.0), detail, self.name)
