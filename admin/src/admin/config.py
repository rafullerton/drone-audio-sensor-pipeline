"""Admin configuration (env prefix ``ADMIN_``)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"ADMIN_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    # ---- detections source ----
    # "redis" (read the detections stream — local/dev) or "cosmos" (prod).
    detections_source: str = field(default_factory=lambda: _env("DETECTIONS_SOURCE", "redis"))
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    recent_window_seconds: int = field(default_factory=lambda: _env_int("RECENT_WINDOW_SECONDS", 86400))
    recent_limit: int = field(default_factory=lambda: _env_int("RECENT_LIMIT", 200))

    cosmos_endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", ""))
    cosmos_database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "drone"))
    cosmos_container: str = field(default_factory=lambda: _env("COSMOS_CONTAINER", "detections"))

    # ---- devices source ----
    # "local" (derive from recent detections — dev) or "iothub" (prod).
    devices_source: str = field(default_factory=lambda: _env("DEVICES_SOURCE", "local"))
    iothub_connection_string: str = field(default_factory=lambda: _env("IOTHUB_CONNECTION_STRING", ""))

    # ---- dashboard tuning (SoH cadence is 60s, so thresholds are 3x/10x) ----
    stale_warning_seconds: int = field(default_factory=lambda: _env_int("STALE_WARNING_SECONDS", 180))
    stale_offline_seconds: int = field(default_factory=lambda: _env_int("STALE_OFFLINE_SECONDS", 600))
    # Hide stray one-off test senders from the Sensors page: a device that is
    # OFFLINE *and* has delivered fewer than this many lifetime bursts (real
    # sensors send thousands; a manual ingest probe a handful, e.g. WEBCAM-PROBE).
    # Their Redis heartbeat lingers forever otherwise. 0 = never prune.
    stray_prune_min_bursts: int = field(default_factory=lambda: _env_int("STRAY_PRUNE_MIN_BURSTS", 100))
    # Per-device audio-delivery heartbeat hashes (written by the AST gate). The
    # Sensors page reads these — liveness from delivered audio, not detections.
    heartbeat_hash: str = field(default_factory=lambda: _env("HEARTBEAT_HASH", "sensors:audio"))
    heartbeat_count_hash: str = field(default_factory=lambda: _env("HEARTBEAT_COUNT_HASH", "sensors:audio_count"))
    recent_detection_red_seconds: int = field(
        default_factory=lambda: _env_int("RECENT_DETECTION_RED_SECONDS", 300)
    )

    # ---- auth ----
    # When true, requires an Entra-authenticated caller (Container Apps Easy Auth
    # sets X-MS-CLIENT-PRINCIPAL-NAME). False = R&D, caller logged as anonymous.
    require_auth: bool = field(default_factory=lambda: _env_bool("REQUIRE_AUTH", False))

    host: str = field(default_factory=lambda: _env("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("PORT", 8080))
    refresh_seconds: int = field(default_factory=lambda: _env_int("REFRESH_SECONDS", 30))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
