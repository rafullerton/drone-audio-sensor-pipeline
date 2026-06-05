"""Audio synthesis and FLAC encoding.

Two signal sources:

  * **Synthetic drone buzz** — a small stack of propeller blade-pass harmonics
    with light frequency wobble plus broadband motor noise, shaped by a flyby
    amplitude envelope (Gaussian around closest point of approach). Self
    contained: needs no external data.
  * **Real clips** — if a directory of ``.wav`` files is provided, a random
    clip is loaded, downmixed to mono, resampled to the target rate, and either
    looped or trimmed to the burst length.

Negative (no-drone) bursts are low-amplitude white noise.

Everything is produced as int16 mono PCM, then encoded to FLAC in memory via
libsndfile (``soundfile``). Lossless, ~50-65% of raw — and never touches disk.
"""

from __future__ import annotations

import glob
import io
import os
import random

import numpy as np
import soundfile as sf

_INT16_MAX = 32767.0


def _dbfs_to_amp(dbfs: float) -> float:
    return float(10.0 ** (dbfs / 20.0))


def white_noise(samples: int, dbfs: float, rng: np.random.Generator) -> np.ndarray:
    """Full-band noise at the given RMS dBFS, as float32 in [-1, 1]."""
    sig = rng.standard_normal(samples).astype(np.float32)
    rms = float(np.sqrt(np.mean(sig**2))) or 1.0
    return sig * (_dbfs_to_amp(dbfs) / rms)


def synthetic_drone(
    samples: int,
    sample_rate: int,
    rng: np.random.Generator,
    *,
    fundamental_hz: float = 110.0,
    n_harmonics: int = 6,
    flyby: bool = True,
) -> np.ndarray:
    """Synthetic multirotor signature with a flyby envelope, float32 [-1, 1]."""
    t = np.arange(samples, dtype=np.float32) / sample_rate

    # Slow blade-pass frequency wobble so it isn't a sterile tone.
    wobble = 1.0 + 0.02 * np.sin(2 * np.pi * 0.7 * t, dtype=np.float32)
    sig = np.zeros(samples, dtype=np.float32)
    for h in range(1, n_harmonics + 1):
        f = fundamental_hz * h * wobble
        phase = 2 * np.pi * np.cumsum(f) / sample_rate
        sig += (1.0 / h) * np.sin(phase, dtype=np.float32)

    # Broadband motor/air noise riding under the tonal stack.
    sig += 0.35 * rng.standard_normal(samples).astype(np.float32)

    if flyby:
        # Gaussian closest-point-of-approach envelope centered in the burst.
        center = samples / 2.0
        width = samples / 5.0
        env = np.exp(-0.5 * ((np.arange(samples) - center) / width) ** 2)
        sig *= env.astype(np.float32)

    peak = float(np.max(np.abs(sig))) or 1.0
    return sig * (0.9 / peak)


def _resample(x: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr:
        return x.astype(np.float32)
    n_dst = int(round(len(x) * dst_sr / src_sr))
    src_t = np.linspace(0.0, 1.0, num=len(x), endpoint=False)
    dst_t = np.linspace(0.0, 1.0, num=n_dst, endpoint=False)
    return np.interp(dst_t, src_t, x).astype(np.float32)


class ClipLibrary:
    """Lazily-indexed pool of real .wav clips for positive bursts."""

    def __init__(self, directory: str) -> None:
        self._dir = directory
        self._paths: list[str] = []
        if directory:
            self._paths = sorted(
                glob.glob(os.path.join(directory, "**", "*.wav"), recursive=True)
            )

    @property
    def available(self) -> bool:
        return bool(self._paths)

    def random_burst(
        self, samples: int, sample_rate: int, rng: random.Random
    ) -> np.ndarray:
        path = rng.choice(self._paths)
        data, src_sr = sf.read(path, dtype="float32", always_2d=True)
        mono = data.mean(axis=1)  # downmix
        mono = _resample(mono, src_sr, sample_rate)
        if len(mono) < samples:  # loop short clips to fill the burst
            reps = int(np.ceil(samples / len(mono)))
            mono = np.tile(mono, reps)
        start = rng.randint(0, max(0, len(mono) - samples))
        return mono[start : start + samples]


def to_int16(signal: np.ndarray) -> np.ndarray:
    clipped = np.clip(signal, -1.0, 1.0)
    return (clipped * _INT16_MAX).astype(np.int16)


def encode_flac(pcm_int16: np.ndarray, sample_rate: int) -> bytes:
    """Encode int16 mono PCM to FLAC bytes in memory."""
    buf = io.BytesIO()
    sf.write(buf, pcm_int16, sample_rate, format="FLAC", subtype="PCM_16")
    return buf.getvalue()


def decode_flac(blob: bytes) -> tuple[np.ndarray, int]:
    """Inverse of :func:`encode_flac` — used by the detector / smoke test."""
    data, sr = sf.read(io.BytesIO(blob), dtype="int16", always_2d=False)
    return data, sr


class BurstSynth:
    """Per-device burst generator. Holds its own RNGs so each device's audio is
    deterministic given the fleet seed, yet distinct from its neighbors."""

    def __init__(self, cfg, device_index: int) -> None:
        self._cfg = cfg
        seed = cfg.fleet.seed + device_index
        self._np = np.random.default_rng(seed)
        self._py = random.Random(seed)
        self._clips = ClipLibrary(cfg.audio.real_clip_dir)

    @property
    def uses_real_clips(self) -> bool:
        return self._clips.available

    def burst(self, *, drone: bool) -> bytes:
        n = self._cfg.burst_samples
        sr = self._cfg.audio.sample_rate
        if drone:
            if self._clips.available:
                sig = self._clips.random_burst(n, sr, self._py)
            else:
                sig = synthetic_drone(n, sr, self._np)
            # Mix a noise floor under the positive so it isn't unnaturally clean.
            sig = sig + white_noise(n, self._cfg.audio.noise_dbfs - 6, self._np)
        else:
            sig = white_noise(n, self._cfg.audio.noise_dbfs, self._np)
        return encode_flac(to_int16(sig), sr)
