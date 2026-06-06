"""Ingest configuration (env prefix ``INGEST_``)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"INGEST_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


@dataclass
class Config:
    # Data plane (Redis) — same stream the simulator writes.
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    stream_key: str = field(default_factory=lambda: _env("REDIS_STREAM", "audio_bursts"))
    maxlen: int = field(default_factory=lambda: _env_int("REDIS_MAXLEN", 2000))

    # Auth. A shared bearer token the phone presents as `Authorization: Bearer`.
    # Empty disables the check (dev only). A future iteration verifies the
    # device identity against IoT Hub / mTLS instead of a shared token.
    auth_token: str = field(default_factory=lambda: _env("AUTH_TOKEN", ""))

    # Reject absurd payloads early. A 5s 16kHz FLAC burst is ~80-160 KB; cap
    # generously so a misbehaving client can't push huge bodies into Redis.
    max_body_bytes: int = field(default_factory=lambda: _env_int("MAX_BODY_BYTES", 2_000_000))

    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
