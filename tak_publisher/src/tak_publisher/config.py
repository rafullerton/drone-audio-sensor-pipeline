"""TAK publisher configuration (env prefix ``TAKPUB_``)."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"TAKPUB_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class RedisConfig:
    url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    group: str = field(default_factory=lambda: _env("GROUP", "tak-publisher"))
    # Unique per replica (= hostname) so the group distributes detections across
    # replicas if KEDA scales out — a fixed "tak-1" made all replicas share one
    # consumer identity (same scaling bug fixed in detector/validator/resampler).
    consumer: str = field(default_factory=lambda: _env("CONSUMER", f"tak-{socket.gethostname()}"))
    block_ms: int = field(default_factory=lambda: _env_int("BLOCK_MS", 5000))
    batch_count: int = field(default_factory=lambda: _env_int("BATCH_COUNT", 100))
    # Failed sends sit unacked in this consumer's PEL; '>' reads never revisit
    # them, so the pipeline re-reads its own PEL (id "0") + reclaims dead
    # consumers' orphans (XPENDING->XCLAIM, Redis-6.0 safe) on this cadence.
    redeliver_interval_s: float = field(default_factory=lambda: _env_float("REDELIVER_INTERVAL_S", 60.0))
    reclaim_idle_ms: int = field(default_factory=lambda: _env_int("RECLAIM_IDLE_MS", 300_000))


@dataclass
class CotConfig:
    event_type: str = field(default_factory=lambda: _env("COT_EVENT_TYPE", "a-u-A"))
    how: str = field(default_factory=lambda: _env("COT_HOW", "m-g"))
    stale_seconds: int = field(default_factory=lambda: _env_int("COT_STALE_SECONDS", 180))
    uid_prefix: str = field(default_factory=lambda: _env("COT_UID_PREFIX", "drone-detection"))
    group_name: str = field(default_factory=lambda: _env("COT_GROUP_NAME", "Cyan"))


@dataclass
class TakConfig:
    """Real TAK server target — inactive until an endpoint is configured."""

    host: str = field(default_factory=lambda: _env("TAK_HOST", ""))
    port: int = field(default_factory=lambda: _env_int("TAK_PORT", 8089))
    use_tls: bool = field(default_factory=lambda: _env_bool("TAK_USE_TLS", True))
    client_cert: str = field(default_factory=lambda: _env("TAK_CLIENT_CERT", ""))
    client_key: str = field(default_factory=lambda: _env("TAK_CLIENT_KEY", ""))
    ca_cert: str = field(default_factory=lambda: _env("TAK_CA_CERT", ""))
    connect_timeout_s: float = field(default_factory=lambda: _env_float("TAK_CONNECT_TIMEOUT_S", 15.0))
    max_reconnect_delay_s: float = field(default_factory=lambda: _env_float("TAK_MAX_RECONNECT_DELAY_S", 60.0))
    # Periodic presence CoT (a real EUD identity, not a bare ping). Two jobs:
    # (1) a TAK-server restart kills the socket SILENTLY — the first write
    # after it "succeeds" into the dead kernel buffer (event acked + lost);
    # the heartbeat detects the dead peer within seconds. (2) presence is what
    # registers the publisher as a connected client/EUD on the server (bare
    # t-x-c-t pings don't). 0 disables.
    heartbeat_seconds: float = field(default_factory=lambda: _env_float("TAK_HEARTBEAT_S", 30.0))
    callsign: str = field(default_factory=lambda: _env("TAK_CALLSIGN", "DRONE-AUDIO-PUBLISHER"))
    # Where the publisher EUD marker sits on a TAK map (default: Patrick SFB).
    presence_lat: float = field(default_factory=lambda: _env_float("TAK_PRESENCE_LAT", 28.4889))
    presence_lon: float = field(default_factory=lambda: _env_float("TAK_PRESENCE_LON", -80.5778))


@dataclass
class Config:
    redis: RedisConfig = field(default_factory=RedisConfig)
    cot: CotConfig = field(default_factory=CotConfig)
    tak: TakConfig = field(default_factory=TakConfig)
    # Sink: "drop" (default — log only, no endpoint yet), "file", or "tak".
    sink: str = field(default_factory=lambda: _env("SINK", "drop"))
    file_dir: str = field(default_factory=lambda: _env("FILE_DIR", "cot_out"))
    dedup_window_seconds: int = field(default_factory=lambda: _env_int("DEDUP_WINDOW_SECONDS", 120))
    dedup_cache_size: int = field(default_factory=lambda: _env_int("DEDUP_CACHE_SIZE", 1024))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
