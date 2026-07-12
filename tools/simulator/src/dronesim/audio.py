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


class SampleClipPlayer:
    """Streams ONE randomly-chosen long .wav as sequential burst-length clips,
    looping at the end. Each clip window is read from disk on demand (the
    hour-long files are never fully loaded into memory), downmixed to mono, and
    resampled to the target rate."""

    def __init__(self, directory: str, *, burst_seconds: float, target_rate: int, rng: random.Random) -> None:
        self._paths = sorted(glob.glob(os.path.join(directory, "*.wav")))
        if not self._paths:
            raise ValueError(f"no .wav files in {directory}")
        self._path = rng.choice(self._paths)  # this device's chosen clip
        info = sf.info(self._path)
        self._src_rate = info.samplerate
        self._total = int(info.frames)
        self._target = target_rate
        self._n = max(1, int(round(burst_seconds * self._src_rate)))
        self._pos = 0
        self.name = os.path.basename(self._path)

    def _read(self, start: int, frames: int) -> np.ndarray:
        data, _ = sf.read(self._path, start=start, frames=frames, dtype="float32", always_2d=True)
        return data.mean(axis=1)

    def next_clip(self) -> tuple[np.ndarray, float]:
        """Return (int16 mono at the target rate, offset_seconds into the file)."""
        offset_s = self._pos / self._src_rate
        end = self._pos + self._n
        if end <= self._total:
            mono = self._read(self._pos, self._n)
        else:  # wrap around the loop point
            head = self._read(self._pos, self._total - self._pos)
            tail = self._read(0, end - self._total)
            mono = np.concatenate([head, tail])
        self._pos = end % self._total
        return to_int16(_resample(mono, self._src_rate, self._target)), offset_s


class BurstSynth:
    """Per-device burst generator. Holds its own RNGs so each device's audio is
    deterministic given the fleet seed, yet distinct from its neighbors.

    Source precedence: a sample-clip directory (sequential replay of one real
    hour) > a real-clip directory (random positive segments) > synthetic."""

    def __init__(self, cfg, device_index: int, sample_clip_dir: str | None = None) -> None:
        self._cfg = cfg
        seed = cfg.fleet.seed + device_index
        self._np = np.random.default_rng(seed)
        self._py = random.Random(seed)
        self._clips = ClipLibrary(cfg.audio.real_clip_dir)
        self.last_source = ""
        self.last_label = ""

        self._sample: SampleClipPlayer | None = None
        # Per-device clip dir (override) wins over the fleet default.
        sd = sample_clip_dir if sample_clip_dir is not None else cfg.audio.sample_clip_dir
        if sd and glob.glob(os.path.join(sd, "*.wav")):
            self._sample = SampleClipPlayer(
                sd,
                burst_seconds=cfg.audio.burst_seconds,
                target_rate=cfg.audio.sample_rate,
                rng=self._py,
            )

    @property
    def uses_sample_clips(self) -> bool:
        return self._sample is not None

    @property
    def uses_real_clips(self) -> bool:
        return self._clips.available

    def burst(self, *, drone: bool) -> bytes:
        n = self._cfg.burst_samples
        sr = self._cfg.audio.sample_rate
        # Positive injection (takes precedence over ambient replay): when the
        # fleet schedules a drone AND a real positive-clip library is present,
        # emit a real 16 kHz drone segment. This is the ONLY path that produces
        # *confirmable* detections — the baked-in sample_clip replay is 8 kHz
        # Shaw ambient whose embedded events don't fire the 16 kHz detector
        # (blade-pass harmonics above the 4 kHz Nyquist are gone). Injection
        # rate is governed by drone_mode/drone_prob, so keep drone_prob low
        # (e.g. ~0.0014 at a 5 s cadence ≈ 1 positive/sensor/hour).
        if drone and self._clips.available:
            sig = self._clips.random_burst(n, sr, self._py)
            # Mix a noise floor under the positive so it isn't unnaturally clean.
            sig = sig + white_noise(n, self._cfg.audio.noise_dbfs - 6, self._np)
            self.last_source = "positive-inject"
            self.last_label = "drone"
            return encode_flac(to_int16(sig), sr)
        # Ambient: sample-clip replay streams the chosen file sequentially and
        # ignores the drone/noise schedule — the file carries its own labeled
        # events (real drones + AE false positives), all 8 kHz Shaw ambient.
        if self._sample is not None:
            pcm, offset_s = self._sample.next_clip()
            self.last_source = f"{self._sample.name}@{offset_s:.0f}s"
            self.last_label = "sample"
            return encode_flac(pcm, sr)
        if drone:
            sig = synthetic_drone(n, sr, self._np)
            # Mix a noise floor under the positive so it isn't unnaturally clean.
            sig = sig + white_noise(n, self._cfg.audio.noise_dbfs - 6, self._np)
            self.last_label = "drone"
        else:
            sig = white_noise(n, self._cfg.audio.noise_dbfs, self._np)
            self.last_label = "noise"
        return encode_flac(to_int16(sig), sr)
