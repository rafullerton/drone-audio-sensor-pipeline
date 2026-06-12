"""Resampler configuration (env prefix ``RESAMPLER_``)."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"RESAMPLER_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


@dataclass
class Config:
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))

    # Source: the 16 kHz stream + a dedicated consumer group (never competes
    # with the archiver or detector).
    source_stream: str = field(default_factory=lambda: _env("SOURCE_STREAM", "audio_bursts"))
    group: str = field(default_factory=lambda: _env("GROUP", "resampler"))
    # Unique per replica (= hostname) so the group distributes work across
    # replicas — a fixed name meant no parallelism. (Same fix as detector.)
    consumer: str = field(default_factory=lambda: _env("CONSUMER", f"resampler-{socket.gethostname()}"))
    block_ms: int = field(default_factory=lambda: _env_int("BLOCK_MS", 5000))
    batch_count: int = field(default_factory=lambda: _env_int("BATCH_COUNT", 50))
    # Reclaim/sweep PEL maintenance (Redis-6.0 compatible; same pattern as the
    # validator). Bursts delivered but never acked (a replica crashed/restarted
    # mid-batch) are reclaimed once idle this long; dead group consumers (stranded
    # hostnames from restarts/scale-downs) are swept once empty + idle.
    # reclaim+sweep run on startup then every maintenance_interval_s.
    reclaim_idle_ms: int = field(default_factory=lambda: _env_int("RECLAIM_IDLE_MS", 300000))
    sweep_idle_ms: int = field(default_factory=lambda: _env_int("SWEEP_IDLE_MS", 900000))
    maintenance_interval_s: int = field(default_factory=lambda: _env_int("MAINTENANCE_INTERVAL_S", 300))

    # Destination: the 8 kHz stream.
    dest_stream: str = field(default_factory=lambda: _env("DEST_STREAM", "audio_bursts_8k"))
    # Small buffer: nothing drains 8k as a consumer group today (the live detector
    # is angels-envy on 16 kHz; GANON validates candidates). 8k only feeds the
    # review Live tap (ephemeral XREVRANGE backfill) and the selectable Kilo path.
    # 100 bursts ≈ 8 min of tail — plenty for the live spectrogram, no point
    # holding 2000. Bump back up if an 8k consumer (Kilo detector) is deployed.
    dest_maxlen: int = field(default_factory=lambda: _env_int("DEST_MAXLEN", 100))

    target_rate: int = field(default_factory=lambda: _env_int("TARGET_RATE", 8000))
    quality: str = field(default_factory=lambda: _env("QUALITY", "HQ"))  # soxr: QQ/LQ/MQ/HQ/VHQ

    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
