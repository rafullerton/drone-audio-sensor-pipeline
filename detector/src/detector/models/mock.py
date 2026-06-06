"""Mock Angels Envy — a stand-in primary detector for local end-to-end tests.

Discriminates the simulator's synthetic drone bursts (tonal propeller harmonics,
higher RMS) from white-noise negatives using band energy + RMS — no TensorFlow
required. NOT a real classifier; it exists so the cascade plumbing can be proven
without the ML stack. The real adapter is :mod:`detector.models.angels_envy`.
"""

from __future__ import annotations

import numpy as np

from .base import FrameScore


class MockAngelsEnvy:
    name = "angels-envy-mock"

    def score_batch(self, items: list[tuple[np.ndarray, int]]) -> list[FrameScore]:
        return [self.score(pcm, sr) for pcm, sr in items]

    def score(self, pcm16: np.ndarray, sample_rate: int) -> FrameScore:
        x = pcm16.astype(np.float32) / 32768.0
        if x.size == 0:
            return FrameScore(drone_score=0.0)
        rms = float(np.sqrt(np.mean(x**2)))

        # Fraction of energy in the propeller band (80-700 Hz), where the
        # synthetic drone's harmonic stack lives and white noise is flat.
        spec = np.abs(np.fft.rfft(x))
        freqs = np.fft.rfftfreq(len(x), 1.0 / sample_rate)
        band = (freqs >= 80) & (freqs <= 700)
        total = float(np.sum(spec**2)) or 1.0
        band_frac = float(np.sum(spec[band] ** 2)) / total

        # Combine into a drone-likeness score in [0, 1].
        rms_term = 1.0 / (1.0 + np.exp(-(rms - 0.06) / 0.02))
        band_term = 1.0 / (1.0 + np.exp(-(band_frac - 0.15) / 0.05))
        score = float(np.clip(0.5 * rms_term + 0.5 * band_term, 0.0, 1.0))
        return FrameScore(
            drone_score=score,
            class_scores={"drone": score, "noise": 1.0 - score},
            subtype_label="unknown" if score >= 0.5 else "no_drone",
        )
