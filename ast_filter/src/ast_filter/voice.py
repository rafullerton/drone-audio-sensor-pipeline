"""Voice / speech detection — the AST stage.

`VoiceDetector.score(pcm16, sr) -> VoiceResult` returns a voice probability in
[0,1]. The real detector is the Audio Spectrogram Transformer (AST, AudioSet
classes), summing the speech-family classes; torch + the checkpoint are heavy
and optional, so it's imported lazily and the factory falls back to the mock.

The mock is a transparent heuristic, NOT a speech classifier: it scores the
fraction of spectral energy in the human-speech band (300-3400 Hz). Band-limited
speech scores high; broadband/low-rumble drone audio scores lower. Conservative
by design (high default threshold) so it doesn't strip drone bursts — wire the
real AST model for production-grade filtering.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import numpy as np

log = logging.getLogger("ast.voice")

_SPEECH_LO_HZ = 300.0
_SPEECH_HI_HZ = 3400.0


@dataclass
class VoiceResult:
    voice_score: float
    label: str = ""


class MockVoice:
    name = "ast-mock"

    def score(self, pcm16: np.ndarray, sample_rate: int) -> VoiceResult:
        if pcm16.size < 256:
            return VoiceResult(0.0, "silence")
        x = pcm16.astype(np.float32) / 32768.0
        spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
        power = spec * spec
        total = float(power.sum()) + 1e-9
        freqs = np.fft.rfftfreq(len(x), d=1.0 / sample_rate)
        band = (freqs >= _SPEECH_LO_HZ) & (freqs <= _SPEECH_HI_HZ)
        ratio = float(power[band].sum()) / total
        return VoiceResult(ratio, "voice" if ratio >= 0.5 else "non_voice")


class AstVoice:
    name = "ast"

    def __init__(self, model_path: str, target_rate: int = 16000) -> None:
        import torch  # noqa: F401  (validate availability early)

        self._target_rate = target_rate
        self._model_path = model_path
        # Real AST wiring (transformers ASTForAudioClassification on a log-mel
        # spectrogram; sum the Speech/Conversation/Narration AudioSet classes).
        # Left to the deployment that ships the checkpoint + torch.
        raise NotImplementedError("real AST model wiring pending (checkpoint + torch)")

    def score(self, pcm16: np.ndarray, sample_rate: int) -> VoiceResult:  # pragma: no cover
        raise NotImplementedError


def _torch_available() -> bool:
    try:
        import torch  # noqa: F401
        return True
    except Exception:
        return False


def build_voice(cfg):
    """Factory: real AST when mode allows and deps+checkpoint are present, else
    the mock heuristic. `mode`: auto / real / mock."""
    mode = cfg.voice.mode
    if mode == "mock":
        return MockVoice()

    can_real = _torch_available() and os.path.exists(cfg.voice.model_path)
    if mode == "real" and not can_real:
        raise RuntimeError(
            f"VOICE_MODE=real but torch/checkpoint unavailable (model_path={cfg.voice.model_path})"
        )
    if can_real:
        try:
            return AstVoice(cfg.voice.model_path, cfg.voice.target_rate)
        except Exception as e:
            log.warning("AST model load failed (%s); using mock", e)
    return MockVoice()
