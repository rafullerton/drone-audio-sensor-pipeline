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
    # Reclaim candidates that were delivered but never acked (a replica crashed/
    # restarted mid-batch) once they've been idle this long, so they don't sit in
    # the PEL forever (which also inflates the KEDA pending metric -> over-scaling).
    reclaim_idle_ms: int = field(default_factory=lambda: _env_int("RECLAIM_IDLE_MS", 300000))
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    detections_maxlen: int = field(default_factory=lambda: _env_int("DETECTIONS_MAXLEN", 10000))


@dataclass
class KiloConfig:
    """Kilo Lani validator (stage 2). Same spectrogram CNN as the detector's
    primary; here it confirms AE first-pass candidates. mu/sigma/method/threshold
    match the deployed Kilo numerics (native per-clip threshold 0.35, mean-over-
    windows)."""

    model_path: str = field(default_factory=lambda: _env("KILO_MODEL_PATH", "models/Kilo_Lani_v9_APR202026.keras"))
    # per_clip_mean normalization (default) makes Kilo level-invariant — fixed
    # mu=-14 was calibrated to Argos-sensor levels and scored ~0 on the hotter
    # live pipeline audio. With per-clip centering, drone clips fire (max) while
    # noise stays ~0; threshold 0.2 / method=max captures the marginal but
    # discriminated drone score. Set KILO_NORM=fixed to restore the original.
    norm: str = field(default_factory=lambda: _env("KILO_NORM", "per_clip_mean"))  # per_clip_mean|fixed
    threshold: float = field(default_factory=lambda: _env_float("KILO_THRESHOLD", 0.2))
    mu: float = field(default_factory=lambda: _env_float("KILO_SPEC_MU", -14.0))
    sigma: float = field(default_factory=lambda: _env_float("KILO_SPEC_SIGMA", 8.5))
    method: str = field(default_factory=lambda: _env("KILO_METHOD", "max"))  # mean|max
    target_rate: int = field(default_factory=lambda: _env_int("KILO_TARGET_RATE", 8000))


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
    # Validator backend: kilo (default, Kilo Lani CNN) | ganon (argos template
    # matcher) | mock. Kilo confirms the AE first pass; ganon stays selectable as
    # the independent-modality second opinion (revert without rebuild).
    backend: str = field(default_factory=lambda: _env("BACKEND", "kilo"))
    kilo: KiloConfig = field(default_factory=KiloConfig)
    ganon: GanonConfig = field(default_factory=GanonConfig)
    cosmos: CosmosConfig = field(default_factory=CosmosConfig)
    # Heavy validations are bounded per replica; scale OUT via more replicas
    # (KEDA on candidate backlog), not up.
    max_concurrency: int = field(default_factory=lambda: _env_int("MAX_CONCURRENCY", 2))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
