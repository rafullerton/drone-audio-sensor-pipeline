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

    def score_batch(self, items: list[tuple[np.ndarray, int]]) -> list[VoiceResult]:
        # The heuristic is cheap; no batching benefit.
        return [self.score(pcm, sr) for pcm, sr in items]


# Human-voice AudioSet classes (any label containing one of these substrings).
# Covers Speech + its male/female/child variants, Conversation, Narration,
# Babbling, Whispering — the human-speech family we treat as voice/PII.
_VOICE_KEYWORDS = ("speech", "conversation", "narration", "babbling", "whispering")


def _resample_to_16k(pcm16: np.ndarray, src_rate: int) -> np.ndarray:
    if src_rate == 16000 or pcm16.size == 0:
        return pcm16
    x = pcm16.astype(np.float32)
    n = int(round(len(x) * 16000 / src_rate))
    return np.interp(
        np.linspace(0.0, 1.0, n, endpoint=False),
        np.linspace(0.0, 1.0, len(x), endpoint=False), x,
    ).astype(np.int16)


class AstVoice:
    """Real Audio Spectrogram Transformer (AudioSet). voice_score = the strongest
    human-speech-family class probability for the burst."""

    name = "ast"

    def __init__(self, model_path: str, target_rate: int = 16000) -> None:
        import torch
        from transformers import ASTForAudioClassification, AutoFeatureExtractor

        self._torch = torch
        self._fe = AutoFeatureExtractor.from_pretrained(model_path)
        self._model = ASTForAudioClassification.from_pretrained(model_path).eval()
        torch.set_num_threads(max(1, (os.cpu_count() or 2)))
        id2label = self._model.config.id2label
        self._voice_idx = [
            i for i, lbl in id2label.items()
            if any(k in lbl.lower() for k in _VOICE_KEYWORDS)
        ]
        log.info("AST loaded: %s (%d voice classes of %d)",
                 model_path, len(self._voice_idx), len(id2label))

    # AST was trained on ~10.24s AudioSet clips; the feature extractor pads a
    # short burst with silence to fill that window, which halves a 5s clip's
    # clip-level speech score. Tile the burst to fill the window so a clip that
    # IS speech (e.g. news) scores like speech.
    _WINDOW = int(16000 * 10.24)

    def _prep(self, pcm16: np.ndarray, sample_rate: int) -> np.ndarray:
        pcm = _resample_to_16k(pcm16, sample_rate)
        if 0 < len(pcm) < self._WINDOW:
            pcm = np.tile(pcm, int(np.ceil(self._WINDOW / len(pcm))))[: self._WINDOW]
        return pcm.astype(np.float32) / 32768.0

    def _from_score(self, s: float) -> VoiceResult:
        return VoiceResult(s, "voice" if s >= 0.5 else "non_voice")

    def score(self, pcm16: np.ndarray, sample_rate: int) -> VoiceResult:
        return self.score_batch([(pcm16, sample_rate)])[0]

    def score_batch(self, items: list[tuple[np.ndarray, int]]) -> list[VoiceResult]:
        """One model forward over the whole batch — amortizes the per-call
        transformer/feature-extractor overhead and uses batched matmuls, the
        sublinear path. Silent clips skip the model."""
        results: list[VoiceResult] = [VoiceResult(0.0, "silence")] * len(items)
        idx, wavs = [], []
        for i, (pcm16, sr) in enumerate(items):
            if pcm16.size < 256:
                continue
            idx.append(i)
            wavs.append(self._prep(pcm16, sr))
        if not idx:
            return results
        # Feature extractor accepts a list of waveforms -> batched input_values.
        inputs = self._fe(wavs, sampling_rate=16000, return_tensors="pt")
        with self._torch.no_grad():
            logits = self._model(**inputs).logits            # (B, num_classes)
            probs = self._torch.sigmoid(logits)
            if self._voice_idx:
                scores = probs[:, self._voice_idx].max(dim=1).values  # (B,)
            else:
                scores = self._torch.zeros(len(idx))
        for j, i in enumerate(idx):
            results[i] = self._from_score(float(scores[j]))
        return results


def _torch_available() -> bool:
    try:
        import torch  # noqa: F401
        import transformers  # noqa: F401
        return True
    except Exception:
        return False


def build_voice(cfg):
    """Factory: real AST when mode allows and torch+transformers are present,
    else the mock heuristic. `mode`: auto / real / mock."""
    mode = cfg.voice.mode
    if mode == "mock":
        return MockVoice()

    can_real = _torch_available()
    if mode == "real" and not can_real:
        raise RuntimeError("VOICE_MODE=real but torch/transformers unavailable")
    if can_real:
        try:
            return AstVoice(cfg.voice.model_path, cfg.voice.target_rate)
        except Exception as e:
            log.warning("AST model load failed (%s); using mock", e)
    return MockVoice()
