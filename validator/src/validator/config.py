"""Validator configuration (env prefix ``VALIDATOR_``)."""

from __future__ import annotations

import os
import socket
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
    # Unique per replica (= hostname) so the group distributes candidates across
    # replicas. A fixed name made all replicas share one consumer identity -> no
    # parallelism, so scaling the validator did nothing. (Same fix as detector.)
    consumer: str = field(default_factory=lambda: _env("CONSUMER", f"validator-{socket.gethostname()}"))
    block_ms: int = field(default_factory=lambda: _env_int("BLOCK_MS", 5000))
    # 32 balances Redis round-trip economy against load distribution: 100 let one
    # replica grab ~10 MB of candidates (and defer its ack seconds) while sibling
    # replicas idled; 8 was a round-trip per ~1 s of work. Keep it a small
    # multiple of max_concurrency.
    batch_count: int = field(default_factory=lambda: _env_int("BATCH_COUNT", 32))
    # Reclaim candidates that were delivered but never acked (a replica crashed/
    # restarted/scaled-down mid-batch) once they've been idle this long, so they
    # don't sit in the PEL forever (which also inflates the KEDA pending metric ->
    # over-scaling). 90 s (was 300 s): a live consumer processes a BATCH_COUNT read
    # in ~1-2 s (sem-bounded), so 90 s is far above any legitimate in-flight hold
    # yet cuts the reclaim-recovery latency tail ~3x. Paired with per-candidate ack
    # (pipeline), which shrinks the orphan blast radius on a kill from a whole read
    # to just the <= max_concurrency in-flight candidates.
    reclaim_idle_ms: int = field(default_factory=lambda: _env_int("RECLAIM_IDLE_MS", 90000))
    # Dead group consumers (stranded hostnames from restarts/scale-downs) are
    # deleted once idle this long AND empty; reclaim+sweep run on startup then
    # every maintenance_interval_s.
    sweep_idle_ms: int = field(default_factory=lambda: _env_int("SWEEP_IDLE_MS", 900000))
    maintenance_interval_s: int = field(default_factory=lambda: _env_int("MAINTENANCE_INTERVAL_S", 300))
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
    # live pipeline audio. With per-clip centering a drone scores well while
    # ambient stays low. Set KILO_NORM=fixed to restore the original.
    norm: str = field(default_factory=lambda: _env("KILO_NORM", "per_clip_mean"))  # per_clip_mean|fixed
    # method=mean + thr=0.55: phone ambient mean-over-windows tops ~0.49 so it's
    # rejected, while a SUSTAINED drone clears 0.55. method=max over-fired on lone
    # spurious windows (ambient max reached ~0.94). Terraform pins these too.
    threshold: float = field(default_factory=lambda: _env_float("KILO_THRESHOLD", 0.55))
    mu: float = field(default_factory=lambda: _env_float("KILO_SPEC_MU", -14.0))
    sigma: float = field(default_factory=lambda: _env_float("KILO_SPEC_SIGMA", 8.5))
    method: str = field(default_factory=lambda: _env("KILO_METHOD", "mean"))  # mean|max
    target_rate: int = field(default_factory=lambda: _env_int("KILO_TARGET_RATE", 8000))


@dataclass
class GanonV4Config:
    """GANON v4 validator (production stage 2). Runs the warm in-process
    GanonDetector from the ganon-v4 package staged at pkg_root; configs/templates/
    model live there too (paths are resolved relative to pkg_root)."""

    pkg_root: str = field(default_factory=lambda: _env("GANON_V4_ROOT", "/app/ganon_v4_pkg"))
    config: str = field(default_factory=lambda: _env("GANON_V4_CONFIG", "ganon_config_8.2s.json"))
    detection_config: str = field(default_factory=lambda: _env("GANON_V4_DET_CONFIG", "drone_8.2WAV.json"))
    template_bank: str = field(default_factory=lambda: _env("GANON_V4_BANK", "templates_drones_2temps.npz"))
    # Label stamped onto each detection's `validator` field (and ganon_detail) so
    # the dashboard/detections show WHICH GANON is confirming. Bump per version
    # (ganon-v6p, ganon-v7, ...) — env-driven so no code change/rebuild is needed.
    name: str = field(default_factory=lambda: _env("GANON_V4_NAME", "ganon-v6p"))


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
    # Validator backend: kilo (default, Kilo Lani CNN) | mock. Kilo confirms the
    # AE first pass. The independent-modality template matcher (GANON) is no
    # longer a backend here — it runs as its own standalone Redis service.
    backend: str = field(default_factory=lambda: _env("BACKEND", "kilo"))
    kilo: KiloConfig = field(default_factory=KiloConfig)
    ganon_v4: GanonV4Config = field(default_factory=GanonV4Config)
    # Confidence the mock fallback needs to confirm (no-model local dev).
    mock_confirm_correlation: float = field(default_factory=lambda: _env_float("MOCK_CONFIRM_CORRELATION", 0.5))
    cosmos: CosmosConfig = field(default_factory=CosmosConfig)
    # Heavy validations are bounded per replica; scale OUT via more replicas
    # (KEDA on candidate backlog), not up.
    max_concurrency: int = field(default_factory=lambda: _env_int("MAX_CONCURRENCY", 4))
    # GANON window stitching — read by the pipeline as top-level cfg.window_* (NOT
    # cfg.redis.*). GANON is calibrated for ~8.2 s windows but candidates are 5 s
    # bursts, so real (esp. Shaw) drones near the gate are lost; prepend the device's
    # previous CONTIGUOUS candidate burst so GANON scores a ~10 s (window_bursts x
    # 5 s) window. 1 = off (5 s, legacy). Contiguous = captured_ms within
    # window_max_gap_ms (a 5 s cadence => ~5000 ms; allow slack).
    window_bursts: int = field(default_factory=lambda: _env_int("WINDOW_BURSTS", 2))
    window_max_gap_ms: int = field(default_factory=lambda: _env_int("WINDOW_MAX_GAP_MS", 7000))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
