"""FLAC -> downsample -> FLAC, with antialiasing.

soxr does the polyphase resampling with a built-in anti-alias filter, so
content above the new Nyquist (4 kHz for an 8 kHz target) is properly attenuated
rather than folded back.
"""

from __future__ import annotations

import io

import numpy as np
import soundfile as sf
import soxr

_INT16_MAX = 32767.0
_RAW_PCM_CODECS = {"", "pcm16", "pcm", "raw", "s16le"}


def _decode(audio: bytes, codec: str, sample_rate_hint: int | None) -> tuple[np.ndarray, int]:
    """int16 mono PCM + sample rate, codec-aware and tolerant of the phones'
    MediaCodec FLAC (bogus STREAMINFO breaks a naive sf.read). Mirrors the
    detector/AST/archiver decoder: raw PCM direct; FLAC block-read; ffmpeg fallback."""
    codec = (codec or "flac").lower()
    if codec in _RAW_PCM_CODECS:
        return np.frombuffer(audio, dtype="<i2"), (sample_rate_hint or 16000)
    try:
        with sf.SoundFile(io.BytesIO(audio)) as snd:
            sr = snd.samplerate
            blocks = []
            while True:
                b = snd.read(frames=65536, dtype="int16", always_2d=False)
                if len(b) == 0:
                    break
                blocks.append(b)
        return (np.concatenate(blocks) if blocks else np.zeros(0, dtype="int16")), sr
    except Exception:
        import av  # lazy: only phone FLAC needs it
        with av.open(io.BytesIO(audio)) as container:
            stream = container.streams.audio[0]
            sr = stream.codec_context.sample_rate or sample_rate_hint or 16000
            resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=sr)
            chunks = []
            for frame in container.decode(stream):
                for rf in resampler.resample(frame):
                    chunks.append(rf.to_ndarray().reshape(-1))
        return (np.concatenate(chunks).astype(np.int16) if chunks else np.zeros(0, dtype="int16")), sr


def downsample_flac(
    audio: bytes, target_rate: int, quality: str = "HQ",
    codec: str = "flac", sample_rate_hint: int | None = None,
) -> tuple[bytes, int, int]:
    """Decode the burst, resample to ``target_rate``, re-encode FLAC.

    Returns (flac_bytes, source_rate, out_samples). No-op (re-encode only) if the
    source is already at the target rate.
    """
    data, src_rate = _decode(audio, codec, sample_rate_hint)
    if src_rate == target_rate:
        out = data
    else:
        flt = data.astype(np.float32) / _INT16_MAX
        res = soxr.resample(flt, src_rate, target_rate, quality=quality)
        out = np.clip(res, -1.0, 1.0)
        out = (out * _INT16_MAX).astype(np.int16)

    buf = io.BytesIO()
    sf.write(buf, out, target_rate, format="FLAC", subtype="PCM_16")
    return buf.getvalue(), int(src_rate), int(len(out))
