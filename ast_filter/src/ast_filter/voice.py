"""Voice / speech detection — the gate stage.

`score(pcm16, sr) -> VoiceResult` returns a voice probability in [0,1]; the
pipeline drops bursts scoring >= the configured threshold.

Backends (``AST_VOICE_BACKEND``):
- **silero** (default): Silero VAD — a ~2 MB ONNX speech-activity detector run
  via onnxruntime, no torch. Single-digit milliseconds per 5 s burst on CPU
  (~100-1000x cheaper than AST), so one small replica covers the whole fleet.
  This is the production gate. voice_score = peak speech probability over the
  burst's frames (any speech window flags the burst as voice/PII).
- **ast**: the original Audio Spectrogram Transformer (AudioSet) — accurate but
  ~2.5 vCPU-s/burst (the old cost driver). Kept selectable for comparison; needs
  torch + transformers + the checkpoint, which the lean image no longer ships.
- **mock**: transparent heuristic (speech-band energy ratio), no model.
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


def _resample(pcm16: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    if src_rate == dst_rate or pcm16.size == 0:
        return pcm16
    x = pcm16.astype(np.float32)
    n = int(round(len(x) * dst_rate / src_rate))
    return np.interp(
        np.linspace(0.0, 1.0, n, endpoint=False),
        np.linspace(0.0, 1.0, len(x), endpoint=False), x,
    ).astype(np.int16)


def _resample_to_16k(pcm16: np.ndarray, src_rate: int) -> np.ndarray:
    return _resample(pcm16, src_rate, 16000)


class SileroVADVoice:
    """Silero VAD (ONNX, onnxruntime) — fast speech-activity gate.

    Runs the streaming VAD over the burst in fixed frames (512 samples @ 16 kHz,
    256 @ 8 kHz), carrying the model's recurrent state across frames.

    Score = **sustained** speech, NOT peak. The longest run of consecutive frames
    above ``frame_threshold`` is measured in seconds and normalized by
    ``speech_ref_seconds`` (capped at 1.0). Human speech is sustained (runs of
    seconds), while tonal machine noise — a stationary drone's propeller, a fan —
    produces only short harmonic spikes that briefly cross the per-frame
    threshold. Peak-probability scoring tripped on those spikes and DROPPED real
    drones (measured: drone 0.51 peak but <0.3 s run; speech ~2.2 s run); the
    sustained metric separates them cleanly. Drop when score >= the gate threshold
    (default 0.5 → ~0.5 s of continuous speech)."""

    name = "silero-vad"

    def __init__(self, model_path: str, target_rate: int = 16000,
                 frame_threshold: float = 0.5, speech_ref_seconds: float = 1.0) -> None:
        import onnxruntime as ort

        opts = ort.SessionOptions()
        # One burst is tiny; avoid oversubscribing threads across replicas.
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self._sess = ort.InferenceSession(
            model_path, sess_options=opts, providers=["CPUExecutionProvider"]
        )
        # Silero supports 16 kHz (512-sample frames) and 8 kHz (256-sample).
        self._sr = 16000 if target_rate >= 12000 else 8000
        self._win = 512 if self._sr == 16000 else 256
        self._frame_threshold = frame_threshold
        self._speech_ref = max(1e-6, speech_ref_seconds)
        self._frame_seconds = self._win / self._sr
        self._inputs = {i.name for i in self._sess.get_inputs()}
        log.info("Silero VAD loaded: %s (sr=%d, frame=%d, frame_thr=%.2f, ref=%.2fs, inputs=%s)",
                 model_path, self._sr, self._win, frame_threshold, speech_ref_seconds,
                 sorted(self._inputs))

    def _from_score(self, s: float) -> VoiceResult:
        return VoiceResult(s, "voice" if s >= 0.5 else "non_voice")

    def _sustained_speech(self, pcm16: np.ndarray, sr: int) -> float:
        """Longest consecutive speech run (seconds) / speech_ref, capped at 1.0."""
        if pcm16.size < self._win:
            return 0.0
        x = _resample(pcm16, sr, self._sr).astype(np.float32) / 32768.0
        state = np.zeros((2, 1, 128), dtype=np.float32)
        sr_t = np.array(self._sr, dtype=np.int64)
        longest = cur = 0
        n = (len(x) // self._win) * self._win
        for i in range(0, n, self._win):
            feed = {"input": x[i:i + self._win].reshape(1, -1).astype(np.float32),
                    "state": state, "sr": sr_t}
            out = self._sess.run(None, {k: v for k, v in feed.items() if k in self._inputs})
            prob = float(np.asarray(out[0]).reshape(-1)[0])
            if len(out) > 1:
                state = np.asarray(out[1], dtype=np.float32)
            if prob >= self._frame_threshold:
                cur += 1
                longest = max(longest, cur)
            else:
                cur = 0
        run_seconds = longest * self._frame_seconds
        return min(1.0, run_seconds / self._speech_ref)

    def score(self, pcm16: np.ndarray, sample_rate: int) -> VoiceResult:
        return self._from_score(self._sustained_speech(pcm16, sample_rate))

    def score_batch(self, items: list[tuple[np.ndarray, int]]) -> list[VoiceResult]:
        # VAD is per-burst cheap; the loop is the batch.
        return [self._from_score(self._sustained_speech(pcm, sr)) for pcm, sr in items]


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
    """Factory. `mode`: auto / real / mock. `backend`: silero (default) / ast.

    mock        -> heuristic, no model.
    silero      -> Silero VAD (ONNX); the production gate. Falls back to mock in
                   `auto` mode if it can't load; raises in `real` mode.
    ast         -> Audio Spectrogram Transformer (needs torch+transformers, not
                   in the lean image).
    """
    mode = cfg.voice.mode
    if mode == "mock":
        return MockVoice()
    backend = (cfg.voice.backend or "silero").lower()

    if backend == "silero":
        try:
            return SileroVADVoice(cfg.voice.silero_path, cfg.voice.target_rate,
                                  cfg.voice.silero_frame_threshold,
                                  cfg.voice.silero_speech_ref_seconds)
        except Exception as e:
            if mode == "real":
                raise RuntimeError(f"VOICE_BACKEND=silero but VAD load failed: {e}")
            log.warning("Silero VAD load failed (%s); using mock", e)
            return MockVoice()

    if backend == "ast":
        can_real = _torch_available()
        if mode == "real" and not can_real:
            raise RuntimeError("VOICE_BACKEND=ast but torch/transformers unavailable")
        if can_real:
            try:
                return AstVoice(cfg.voice.model_path, cfg.voice.target_rate)
            except Exception as e:
                log.warning("AST model load failed (%s); using mock", e)
        return MockVoice()

    log.warning("unknown VOICE_BACKEND=%r; using mock", backend)
    return MockVoice()
