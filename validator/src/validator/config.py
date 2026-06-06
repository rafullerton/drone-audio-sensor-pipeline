"""Validator configuration (env prefix ``VALIDATOR_``)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"VALIDATOR_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


@dataclass
class RedisConfig:
    url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    candidates_stream: str = field(default_factory=lambda: _env("CANDIDATES_STREAM", "detection_candidates"))
    group: str = field(default_factory=lambda: _env("GROUP", "validator"))
    consumer: str = field(default_factory=lambda: _env("CONSUMER", "validator-1"))
    block_ms: int = field(default_factory=lambda: _env_int("BLOCK_MS", 5000))
    batch_count: int = field(default_factory=lambda: _env_int("BATCH_COUNT", 8))
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    detections_maxlen: int = field(default_factory=lambda: _env_int("DETECTIONS_MAXLEN", 10000))


@dataclass
class GanonConfig:
    # auto (real if a command is configured, else mock) / real / mock.
    mode: str = field(default_factory=lambda: _env("GANON_MODE", "auto"))
    # Command template for the real Ganon CLI; {wav} and {out} are substituted
    # with the burst WAV path and a JSON output path. e.g.:
    #   "python /opt/argos-ganon/ganon_cli.py --wav {wav} --json {out}"
    cmd: str = field(default_factory=lambda: _env("GANON_CMD", ""))
    timeout_s: float = field(default_factory=lambda: _env_float("GANON_TIMEOUT_S", 20.0))
    # Minimum template correlation for Ganon to confirm.
    confirm_correlation: float = field(default_factory=lambda: _env_float("GANON_CONFIRM_CORRELATION", 0.5))


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class CosmosConfig:
    """Cosmos DB detections store (Firestore parity). Disabled by default so the
    validator runs locally with no Azure dependency; the deployed app enables it
    and authenticates with its managed identity (DefaultAzureCredential)."""

    enabled: bool = field(default_factory=lambda: _env_bool("COSMOS_ENABLED", False))
    endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", ""))
    database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "drone"))
    container: str = field(default_factory=lambda: _env("COSMOS_CONTAINER", "detections"))
    # Per-origin retention (TTL seconds). Real-device detections are kept 30
    # days; simulator detections expire fast so test runs don't accumulate.
    sim_ttl_seconds: int = field(default_factory=lambda: _env_int("COSMOS_SIM_TTL_SECONDS", 3600))
    prod_ttl_seconds: int = field(default_factory=lambda: _env_int("COSMOS_PROD_TTL_SECONDS", 2_592_000))

    def ttl_for(self, origin: str) -> int:
        return self.sim_ttl_seconds if origin == "sim" else self.prod_ttl_seconds


@dataclass
class Config:
    redis: RedisConfig = field(default_factory=RedisConfig)
    ganon: GanonConfig = field(default_factory=GanonConfig)
    cosmos: CosmosConfig = field(default_factory=CosmosConfig)
    # Ganon is CPU-heavy; cap how many validations run at once per replica.
    # Scale OUT via more replicas (KEDA on candidate backlog), not up.
    max_concurrency: int = field(default_factory=lambda: _env_int("MAX_CONCURRENCY", 2))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
