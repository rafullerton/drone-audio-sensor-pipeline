"""Review-plane configuration (env prefix ``REVIEW_``).

The QST analog: serves a single-process SPA+API that taps the Redis data plane
for live audio and reads Cosmos (or Redis, locally) for detections + the
signature library. Azure SDKs are imported lazily so the local default
(Redis + in-memory signatures) runs with no Azure dependency.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"REVIEW_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))

    # ---- live spectral streaming (the WS fan-out tap) ----
    # Tap source. 8k is plenty for a display spectrogram (QST streams 8 kHz);
    # set to "audio_bursts" for a simulator-only loop (no resampler running).
    live_stream: str = field(default_factory=lambda: _env("LIVE_STREAM", "audio_bursts_8k"))
    # Block per XREAD poll (ms). A viewer is an EPHEMERAL tap (XREAD from "$"),
    # never a consumer group — it must not steal bursts from detector/archiver.
    live_block_ms: int = field(default_factory=lambda: _env_int("LIVE_BLOCK_MS", 5000))
    live_count: int = field(default_factory=lambda: _env_int("LIVE_COUNT", 8))

    # ---- detections (browse / map / facets) ----
    # "redis" (read the detections stream — local/dev) or "cosmos" (prod).
    detections_source: str = field(default_factory=lambda: _env("DETECTIONS_SOURCE", "redis"))
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    recent_window_seconds: int = field(default_factory=lambda: _env_int("RECENT_WINDOW_SECONDS", 3600))
    recent_limit: int = field(default_factory=lambda: _env_int("RECENT_LIMIT", 500))

    cosmos_endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", ""))
    cosmos_database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "drone"))
    cosmos_container: str = field(default_factory=lambda: _env("COSMOS_CONTAINER", "detections"))

    # ---- signature library (app-owned, durable, mutable) ----
    # "memory" (in-process — local/dev) or "cosmos" (prod: a separate container,
    # partition key /site, NO TTL — signatures persist, unlike TTL'd detections).
    signatures_source: str = field(default_factory=lambda: _env("SIGNATURES_SOURCE", "memory"))
    signatures_container: str = field(default_factory=lambda: _env("SIGNATURES_CONTAINER", "signatures"))

    # ---- map config (served to the SPA, like QST's /api/config/map) ----
    map_tile_style_url: str = field(
        default_factory=lambda: _env(
            "MAP_TILE_STYLE_URL",
            "https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json",
        )
    )
    map_default_lat: float = field(default_factory=lambda: _env_float("MAP_DEFAULT_LAT", 0.0))
    map_default_lon: float = field(default_factory=lambda: _env_float("MAP_DEFAULT_LON", 0.0))
    map_default_zoom: float = field(default_factory=lambda: _env_float("MAP_DEFAULT_ZOOM", 2.0))

    # ---- auth ----
    # When true, requires an Entra-authenticated caller (Container Apps Easy Auth
    # sets X-MS-CLIENT-PRINCIPAL-NAME). False = R&D, caller logged as anonymous.
    require_auth: bool = field(default_factory=lambda: _env_bool("REQUIRE_AUTH", False))

    host: str = field(default_factory=lambda: _env("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("PORT", 8080))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
