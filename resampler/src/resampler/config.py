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
    # The review Live tap IS the 8k consumer (ephemeral XREVRANGE backfill +
    # XREAD tail). This stream is fleet-wide, so the maxlen is shared across ALL
    # active sensors, NOT per device: at 100 entries the whole fleet (~33 Shaw
    # stations) churns the buffer in ~26 s, so any single device — especially a
    # QST sensor that arrives in delayed clumps — is frequently absent and the
    # Live spectrogram opens blank. 2000 holds several minutes fleet-wide so
    # every device is reliably present for backfill (~60 MB of 8k FLAC on the
    # C1; keep an eye on used_memory). The earlier "100 ≈ 8 min" assumed a single
    # device — wrong for a shared stream.
    dest_maxlen: int = field(default_factory=lambda: _env_int("DEST_MAXLEN", 2000))

    target_rate: int = field(default_factory=lambda: _env_int("TARGET_RATE", 8000))
    quality: str = field(default_factory=lambda: _env("QUALITY", "HQ"))  # soxr: QQ/LQ/MQ/HQ/VHQ

    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
