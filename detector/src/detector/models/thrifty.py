"""Thrifty — OWA (one-way-attack drone) primary detector.

A vendor YAMNet-architecture ONNX model (yamnet_1.4.3.40, "SD_OWA_UAS") that
scores the Shahed-136/Geran "moped" acoustic signature. Runs on the SAME
PrimaryDetector interface as Angels Envy so the pipeline routes to it by SITE
(see router.py). Distinct from Angels Envy, which is the QUAD detector.

Model I/O (reverse-engineered + validated against known clips, since the zip
shipped no preprocessing spec — CONFIRM against the vendor spec before trusting
the absolute threshold in production):
  * input  x: [batch, 96, 256] float — log-mel spectrogram patches, 256 mel
    bands, YAMNet framing (16 kHz, 25 ms win / 10 ms hop, 96-frame 0.96 s
    patches). n_fft=2048 gave the cleanest OWA-vs-quad margin in validation.
  * output y: [batch, 2] sigmoid = [UAS, OWA]. Validation (peak over patches):
        Shahed seed  UAS 0.99 / OWA 1.00      quad (usafa)  UAS 0.98 / OWA 0.46
        moped conf   UAS 1.00 / OWA 1.00      (moped ≈ Shahed engine → OWA high,
    correct). So OWA = y[:,1] separates attack-drone from quad; drone_score uses
    it. y[:,0] (UAS/activity) is kept in class_scores for context.

onnxruntime + librosa import lazily in __init__ so the quad-only deployment
(no OWA site) never loads them — Thrifty is built only when a site routes to it.
"""

from __future__ import annotations

import logging

import numpy as np

from .base import FrameScore, resample_to

log = logging.getLogger("detector")

# Validated preprocessing constants (see module docstring).
SR = 16000
N_FFT = 2048
HOP = 160          # 10 ms
WIN = 400          # 25 ms
N_MELS = 256
FMIN = 0.0
FMAX = 8000.0
PATCH_FRAMES = 96  # 0.96 s
PATCH_HOP = 48     # 0.48 s


class Thrifty:
    name = "thrifty"

    def __init__(self, model_path: str, target_rate: int = SR) -> None:
        import librosa
        import onnxruntime as ort

        self._librosa = librosa
        self._target_rate = target_rate
        self._sess = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
        self._in = self._sess.get_inputs()[0].name
        # Precompute the mel filterbank once (librosa caches, but be explicit).
        self._mel_fb = librosa.filters.mel(
            sr=SR, n_fft=N_FFT, n_mels=N_MELS, fmin=FMIN, fmax=FMAX)
        log.info("Thrifty (OWA) loaded: model=%s rate=%d", model_path, target_rate)

    def _patches(self, pcm16: np.ndarray, sr: int) -> np.ndarray:
        """int16 PCM -> (n_patches, 96, 256) log-mel patches."""
        pcm = resample_to(pcm16, sr, self._target_rate)
        if pcm.size == 0:
            return np.zeros((0, PATCH_FRAMES, N_MELS), np.float32)
        wav = pcm.astype(np.float32) / 32768.0
        power = np.abs(self._librosa.stft(
            wav, n_fft=N_FFT, hop_length=HOP, win_length=WIN)) ** 2
        mel = self._mel_fb @ power                      # (256, frames)
        logmel = np.log(mel + 1e-3).T.astype(np.float32)  # (frames, 256)
        out = []
        last = max(1, len(logmel) - PATCH_FRAMES + 1)
        for st in range(0, last, PATCH_HOP):
            p = logmel[st:st + PATCH_FRAMES]
            if len(p) == PATCH_FRAMES:
                out.append(p)
        return np.asarray(out, np.float32) if out else np.zeros(
            (0, PATCH_FRAMES, N_MELS), np.float32)

    @staticmethod
    def _frame(owa: float, uas: float) -> FrameScore:
        return FrameScore(
            drone_score=owa,
            class_scores={"owa": owa, "uas": uas},
            subtype_label="owa" if owa >= 0.5 else "no_owa",
            subtype_confidence=owa,
        )

    def score(self, pcm16: np.ndarray, sample_rate: int) -> FrameScore:
        return self.score_batch([(pcm16, sample_rate)])[0]

    def score_batch(self, items: list[tuple[np.ndarray, int]]) -> list[FrameScore]:
        """Score each burst as the MAX OWA prob over its 0.96 s patches (a drone
        may occupy only part of the 5 s burst). All patches across the batch run
        the ONNX graph in ONE call, then split back per burst."""
        results: list[FrameScore] = [self._frame(0.0, 0.0)] * len(items)
        all_patches, spans = [], []
        offset = 0  # cumulative PATCH count (not array count) into the concat
        for pcm16, sr in items:
            p = self._patches(pcm16, sr)
            spans.append((offset, offset + len(p)))
            offset += len(p)
            if len(p):
                all_patches.append(p)
        if not all_patches:
            return results
        x = np.concatenate(all_patches, axis=0)          # (total_patches, 96, 256)
        y = self._sess.run(None, {self._in: x})[0]        # (total_patches, 2)
        for i, (a, b) in enumerate(spans):
            if b > a:
                seg = y[a:b]
                results[i] = self._frame(float(seg[:, 1].max()), float(seg[:, 0].max()))
        return results
