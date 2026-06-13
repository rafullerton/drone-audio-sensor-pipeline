"""Burst loudness helper — the cheap pre-scoring floor.

This floor is what makes the detector build **Angels Envy Triple Oak** (plain
Angels Envy + the loudness floor; `model_version=triple-oak`).

A 5 s burst whose RMS is below the configured dBFS floor is near-silence (the
digital noise floor of a quiet room), where the Angels Envy head and the GANON
matcher both hallucinate a drone in the noise. The level is computed once per
burst BEFORE the expensive YAMNet scoring, so sub-floor bursts are never scored,
gated, or emitted as candidates — cheaper AND it removes a whole class of false
positive.

Validated 2026-06-13 against real audio: bedroom false positives sit at ~-68
dBFS; a -50 dBFS floor suppressed 22/22 observed bedroom FPs while keeping 84/84
real Shaw field detections (loudest window ~-28 dBFS) — a ~30-40 dB margin on
both sides. (The level, not a scene classifier, is what separates the two: real
faint drones also read as "Silence" to YAMNet, so a class-veto kills recall.)
"""

from __future__ import annotations

import math

import numpy as np


def dbfs(pcm16) -> float:
    """RMS level of an int16 PCM burst in dBFS (0 dB = full scale).

    Empty/silent input returns -inf so it is always below any finite floor.
    Rate-independent (pure amplitude), so it can run on the native burst before
    any resampling.
    """
    if pcm16 is None:
        return float("-inf")
    x = np.asarray(pcm16, dtype=np.float32)
    if x.size == 0:
        return float("-inf")
    rms = float(np.sqrt(np.mean((x / 32768.0) ** 2)))
    return 20.0 * math.log10(rms) if rms > 0.0 else float("-inf")


def passes_floor(pcm16, floor_dbfs: float) -> bool:
    """True if the burst is at or above the loudness floor (i.e. loud enough to
    be worth scoring)."""
    return dbfs(pcm16) > floor_dbfs
