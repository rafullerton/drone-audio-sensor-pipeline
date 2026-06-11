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

    # Destination: the 8 kHz stream.
    dest_stream: str = field(default_factory=lambda: _env("DEST_STREAM", "audio_bursts_8k"))
    dest_maxlen: int = field(default_factory=lambda: _env_int("DEST_MAXLEN", 2000))

    target_rate: int = field(default_factory=lambda: _env_int("TARGET_RATE", 8000))
    quality: str = field(default_factory=lambda: _env("QUALITY", "HQ"))  # soxr: QQ/LQ/MQ/HQ/VHQ

    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
