"""Package a device's hour of bursts into a single FLAC blob + manifest.

Each stream entry is one 5-second FLAC burst. We decode them, concatenate the
PCM in capture order, and re-encode a single hourly FLAC. A sidecar JSON
manifest records exactly which bursts went in (seq, timestamp, samples) so the
hourly file is auditable and gaps are visible.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field

import numpy as np
import soundfile as sf


@dataclass
class Burst:
    device_id: str
    origin: str
    seq: int
    captured_ms: int
    sample_rate: int
    site: str
    flac: bytes


@dataclass
class HourBucket:
    device_id: str
    origin: str
    hour_key: str  # "YYYY/MM/DD/HH" (UTC)
    opened_monotonic: float
    bucket_start: int = 0  # epoch seconds of the window start
    sample_rate: int = 0
    site: str = ""
    bursts: list[Burst] = field(default_factory=list)
    msg_ids: list[bytes] = field(default_factory=list)  # stream ids to ack on flush

    def add(self, b: Burst, msg_id: bytes | None = None) -> None:
        if not self.sample_rate:
            self.sample_rate = b.sample_rate
            self.site = b.site
        self.bursts.append(b)
        if msg_id is not None:
            self.msg_ids.append(msg_id)


def _decode(flac: bytes) -> np.ndarray:
    data, _sr = sf.read(io.BytesIO(flac), dtype="int16", always_2d=False)
    return data


def package(bucket: HourBucket) -> tuple[bytes, bytes]:
    """Return (hourly_flac_bytes, manifest_json_bytes)."""
    ordered = sorted(bucket.bursts, key=lambda b: (b.captured_ms, b.seq))
    pcm_parts: list[np.ndarray] = []
    entries = []
    for b in ordered:
        pcm = _decode(b.flac)
        pcm_parts.append(pcm)
        entries.append(
            {
                "seq": b.seq,
                "captured_ms": b.captured_ms,
                "samples": int(len(pcm)),
                "flac_bytes": len(b.flac),
            }
        )

    pcm = np.concatenate(pcm_parts) if pcm_parts else np.zeros(0, dtype=np.int16)
    buf = io.BytesIO()
    sf.write(buf, pcm, bucket.sample_rate or 16000, format="FLAC", subtype="PCM_16")
    flac_bytes = buf.getvalue()

    manifest = {
        "device_id": bucket.device_id,
        "origin": bucket.origin,
        "hour": bucket.hour_key,
        "site": bucket.site,
        "sample_rate": bucket.sample_rate,
        "burst_count": len(ordered),
        "total_samples": int(len(pcm)),
        "duration_s": round(len(pcm) / (bucket.sample_rate or 16000), 2),
        "first_captured_ms": ordered[0].captured_ms if ordered else None,
        "last_captured_ms": ordered[-1].captured_ms if ordered else None,
        "hourly_flac_bytes": len(flac_bytes),
        "bursts": entries,
    }
    return flac_bytes, json.dumps(manifest, indent=2).encode()
