"""Primary-detector interface + shared audio helpers.

``PrimaryDetector.score`` takes int16 mono PCM at some sample rate and returns a
:class:`FrameScore`. Implementations resample to their required rate internally
(AE -> 16 kHz for YAMNet).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

import numpy as np


@dataclass
class FrameScore:
    drone_score: float
    class_scores: dict[str, float] = field(default_factory=dict)
    subtype_label: str = ""
    subtype_confidence: float = 0.0


class PrimaryDetector(Protocol):
    name: str

    def score(self, pcm16: np.ndarray, sample_rate: int) -> FrameScore: ...


def resample_to(pcm16: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Resample int16 mono PCM. Linear interpolation — adequate for upsampling
    8k -> 16k (no new high-frequency content to alias). Returns int16."""
    if src_rate == dst_rate:
        return pcm16
    x = pcm16.astype(np.float32)
    n_dst = int(round(len(x) * dst_rate / src_rate))
    src_t = np.linspace(0.0, 1.0, num=len(x), endpoint=False)
    dst_t = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
    return np.interp(dst_t, src_t, x).astype(np.int16)
