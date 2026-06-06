"""Burst audio decode — codec-aware, tolerant of the phones' FLAC.

Mirrors the detector's decoder: phones fall back to raw int16 PCM, and when they
do emit FLAC the MediaCodec STREAMINFO breaks libsndfile ("array is too big" /
"psf_fseek failed"). Branch on codec, block-read, and fall back to ffmpeg (PyAV)
for anything soundfile can't read, so the voice filter sees the same audio AE
would.
"""

from __future__ import annotations

import io
import logging

import numpy as np
import soundfile as sf

log = logging.getLogger("ast.audio")

_RAW_PCM_CODECS = {"", "pcm16", "pcm", "raw", "s16le"}


def decode_burst(audio: bytes, codec: str, sample_rate_hint: int | None) -> tuple[np.ndarray, int]:
    """Return (int16 mono PCM, sample_rate)."""
    codec = (codec or "flac").lower()
    if codec in _RAW_PCM_CODECS:
        pcm = np.frombuffer(audio, dtype="<i2")
        return pcm, sample_rate_hint or 16000
    return _decode_flac(audio, sample_rate_hint)


def _decode_flac(blob: bytes, sr_hint: int | None) -> tuple[np.ndarray, int]:
    try:
        with sf.SoundFile(io.BytesIO(blob)) as snd:
            sr = snd.samplerate
            blocks = []
            while True:
                block = snd.read(frames=65536, dtype="int16", always_2d=False)
                if len(block) == 0:
                    break
                blocks.append(block)
        pcm = np.concatenate(blocks) if blocks else np.zeros(0, dtype="int16")
        return pcm, sr
    except Exception as e:
        log.debug("soundfile decode failed (%s); falling back to ffmpeg", e)
        return _decode_with_ffmpeg(blob, sr_hint)


def _decode_with_ffmpeg(blob: bytes, sr_hint: int | None) -> tuple[np.ndarray, int]:
    import av  # lazy: only phone-sourced FLAC needs this

    with av.open(io.BytesIO(blob)) as container:
        stream = container.streams.audio[0]
        sr = stream.codec_context.sample_rate or sr_hint or 16000
        resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=sr)
        chunks = []
        for frame in container.decode(stream):
            for rframe in resampler.resample(frame):
                chunks.append(rframe.to_ndarray().reshape(-1))
    pcm = np.concatenate(chunks).astype(np.int16) if chunks else np.zeros(0, dtype="int16")
    return pcm, sr
