"""Archiver configuration (env prefix ``ARCHIVER_``)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"ARCHIVER_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


@dataclass
class RedisConfig:
    url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    stream_key: str = field(default_factory=lambda: _env("REDIS_STREAM", "audio_bursts"))
    group: str = field(default_factory=lambda: _env("REDIS_GROUP", "archiver"))
    consumer: str = field(default_factory=lambda: _env("REDIS_CONSUMER", "archiver-1"))
    block_ms: int = field(default_factory=lambda: _env_int("REDIS_BLOCK_MS", 5000))
    batch_count: int = field(default_factory=lambda: _env_int("REDIS_BATCH_COUNT", 100))


@dataclass
class BlobConfig:
    """Azure Blob target. Auth precedence:
      1. ``ARCHIVER_BLOB_CONNECTION_STRING`` (Azurite or account key), else
      2. ``ARCHIVER_BLOB_ACCOUNT_URL`` + DefaultAzureCredential (managed identity).
    """

    connection_string: str = field(default_factory=lambda: _env("BLOB_CONNECTION_STRING", ""))
    account_url: str = field(default_factory=lambda: _env("BLOB_ACCOUNT_URL", ""))
    container: str = field(default_factory=lambda: _env("BLOB_CONTAINER", "audio"))
    # Provenance prefixes. The Terraform lifecycle rules key off these.
    sim_prefix: str = field(default_factory=lambda: _env("SIM_PREFIX", "sim"))
    prod_prefix: str = field(default_factory=lambda: _env("PROD_PREFIX", "prod"))
    # Tier to set on upload. sim data is written straight to Cold (it only
    # needs to live ~48h); prod lands Hot/Cool and the lifecycle ages it.
    sim_upload_tier: str = field(default_factory=lambda: _env("SIM_UPLOAD_TIER", "Cold"))
    prod_upload_tier: str = field(default_factory=lambda: _env("PROD_UPLOAD_TIER", "Hot"))


@dataclass
class BatchConfig:
    # Bucketing window. Real default is one clock hour (3600s). A bucket also
    # flushes if held open longer than max_open_seconds (covers low-traffic
    # devices and clean shutdown); set both small to exercise the path in tests.
    window_seconds: int = field(default_factory=lambda: _env_int("WINDOW_SECONDS", 3600))
    max_open_seconds: int = field(default_factory=lambda: _env_int("MAX_OPEN_SECONDS", 3900))
    flush_check_seconds: float = field(default_factory=lambda: _env_float("FLUSH_CHECK_SECONDS", 30.0))


@dataclass
class Config:
    redis: RedisConfig = field(default_factory=RedisConfig)
    blob: BlobConfig = field(default_factory=BlobConfig)
    batch: BatchConfig = field(default_factory=BatchConfig)
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
