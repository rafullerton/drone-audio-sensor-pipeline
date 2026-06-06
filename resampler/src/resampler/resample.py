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


def downsample_flac(flac: bytes, target_rate: int, quality: str = "HQ") -> tuple[bytes, int, int]:
    """Decode FLAC, resample to ``target_rate``, re-encode FLAC.

    Returns (flac_bytes, source_rate, out_samples). No-op (re-encode only) if the
    source is already at the target rate.
    """
    data, src_rate = sf.read(io.BytesIO(flac), dtype="int16", always_2d=False)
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
