"""Stage-2 validator backends — Kilo Lani (default) and a mock fallback.

The validator confirms the detector's (Angels Envy) first-pass candidates. The
deployed backend is **Kilo Lani** (a spectrogram CNN, 8 kHz); the mock
(autocorrelation harmonicity) lets the cascade run with no model for local dev.

The independent-modality template matcher (GANON) used to be vendored here and
selected via VALIDATOR_BACKEND=ganon. It now lives in its own repo and runs as a
standalone Redis-consuming service (built/deployed separately), so it is no
longer a backend of this process — the validator is Kilo + mock only.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field

import numpy as np
import soundfile as sf

log = logging.getLogger("validator.backends")


@dataclass
class ValidationResult:
    confirmed: bool
    correlation: float       # the backend's confidence/score (Kilo drone prob)
    detail: str = ""
    validator_name: str = "kilo"
    # Structured payload from the winning candidate (GANON): prob_tp + stage
    # probs, band/time bounds, platform, and the full spectral Features blob.
    # Empty for backends that don't produce one (Kilo/mock). Persisted to Cosmos
    # as the nested `ganon` object + a few promoted scalars for querying.
    extra: dict = field(default_factory=dict)


class MockValidator:
    name = "mock"

    def __init__(self, confirm_correlation: float) -> None:
        self._threshold = confirm_correlation

    def validate(self, pcm16: np.ndarray, sample_rate: int) -> ValidationResult:
        x = pcm16.astype(np.float32)
        if x.size < sample_rate // 50:
            return ValidationResult(False, 0.0, "too_short", "mock")
        x = x - x.mean()
        denom = float(np.dot(x, x)) or 1.0
        # Autocorrelation peak in the propeller fundamental band (80-700 Hz):
        # a periodic drone signature peaks; broadband noise doesn't.
        lo = max(1, sample_rate // 700)
        hi = min(len(x) - 1, sample_rate // 80)
        best = 0.0
        for lag in range(lo, hi):
            best = max(best, float(np.dot(x[:-lag], x[lag:])) / denom)
        corr = float(np.clip(best, 0.0, 1.0))
        return ValidationResult(corr >= self._threshold, corr, "autocorr", "mock")


def build_validator(cfg):
    """Stage-2 validator factory. backend: ganon-v4 (production) | kilo | mock."""
    backend = getattr(cfg, "backend", "kilo").lower()

    if backend in ("ganon-v4", "ganon_v4", "ganonv4"):
        try:
            from .ganon_v4 import GanonV4Validator
            g = cfg.ganon_v4
            return GanonV4Validator(g.pkg_root, g.config, g.detection_config, g.template_bank,
                                    name=getattr(g, "name", "ganon-v6"))
        except Exception as e:
            log.warning("GANON v4 validator load failed (%s); falling back to mock", e)
            return MockValidator(cfg.mock_confirm_correlation)

    if backend == "kilo":
        try:
            from .kilo_validator import KiloValidator
            k = cfg.kilo
            return KiloValidator(k.model_path, k.threshold, k.mu, k.sigma, k.method, k.target_rate, k.norm)
        except Exception as e:
            log.warning("Kilo validator load failed (%s); falling back to mock", e)
            return MockValidator(cfg.mock_confirm_correlation)

    return MockValidator(cfg.mock_confirm_correlation)


def decode_flac(blob: bytes) -> tuple[np.ndarray, int]:
    data, sr = sf.read(io.BytesIO(blob), dtype="int16", always_2d=False)
    return data, int(sr)
