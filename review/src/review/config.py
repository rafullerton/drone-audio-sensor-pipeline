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
    # On connect, replay this many of the most-recent buffered bursts (per filter)
    # so the spectrogram fills immediately instead of waiting for the next burst.
    # 0 disables. live_backfill_scan caps how many stream entries we scan to find
    # them when a device/site filter is set.
    live_backfill_count: int = field(default_factory=lambda: _env_int("LIVE_BACKFILL_COUNT", 12))
    live_backfill_scan: int = field(default_factory=lambda: _env_int("LIVE_BACKFILL_SCAN", 400))

    # ---- detections (browse / map / facets) ----
    # "redis" (read the detections stream — local/dev) or "cosmos" (prod).
    detections_source: str = field(default_factory=lambda: _env("DETECTIONS_SOURCE", "redis"))
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    recent_window_seconds: int = field(default_factory=lambda: _env_int("RECENT_WINDOW_SECONDS", 86400))
    recent_limit: int = field(default_factory=lambda: _env_int("RECENT_LIMIT", 500))

    cosmos_endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", ""))
    cosmos_database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "drone"))
    cosmos_container: str = field(default_factory=lambda: _env("COSMOS_CONTAINER", "detections"))

    # ---- signature library (app-owned, durable, mutable) ----
    # "memory" (in-process — local/dev) or "cosmos" (prod: a separate container,
    # partition key /site, NO TTL — signatures persist, unlike TTL'd detections).
    signatures_source: str = field(default_factory=lambda: _env("SIGNATURES_SOURCE", "memory"))
    signatures_container: str = field(default_factory=lambda: _env("SIGNATURES_CONTAINER", "signatures"))
    # Baked reference signatures (the 6 imported from QST). Loaded in-memory at
    # startup and overlaid on the backend, so the reference set costs ZERO
    # database access — the fix for QST's always-on Cloud SQL bill. Set empty to
    # disable. Default: the seed shipped inside the package/image.
    signatures_seed: str = field(default_factory=lambda: _env(
        "SIGNATURES_SEED", os.path.join(os.path.dirname(__file__), "seed", "signatures.json")))

    # ---- device picker (Multi view) ----
    # "heartbeat" (audio-delivery liveness from the AST gate's sensors:audio
    # heartbeats — agrees with the admin Sensors page; the right "can I watch a
    # spectrogram" signal) or "live" (distinct devices on the live stream).
    devices_source: str = field(default_factory=lambda: _env("DEVICES_SOURCE", "heartbeat"))
    heartbeat_hash: str = field(default_factory=lambda: _env("HEARTBEAT_HASH", "sensors:audio"))
    heartbeat_count_hash: str = field(default_factory=lambda: _env("HEARTBEAT_COUNT_HASH", "sensors:audio_count"))
    # Audio-delivery staleness (match admin so the two pages agree).
    stale_warning_seconds: int = field(default_factory=lambda: _env_int("STALE_WARNING_SECONDS", 180))
    stale_offline_seconds: int = field(default_factory=lambda: _env_int("STALE_OFFLINE_SECONDS", 600))

    # ---- audio archive (Blob) — availability across Hot/Cool/Archive ----
    # Connection string for the audio storage account (same one the archiver
    # uses). Unset → the Availability page reports "not configured".
    blob_connection_string: str = field(default_factory=lambda: _env("BLOB_CONNECTION_STRING", ""))
    blob_container: str = field(default_factory=lambda: _env("BLOB_CONTAINER", "audio"))
    # Cosmos audio_catalog: fast Cool/Archive availability (age-derived, no blob
    # walk). Reuses the cosmos_* endpoint/db above. Age policy mirrors the prod
    # lifecycle: Hot <1d, Cool 1-30d, Archive >30d.
    catalog_container: str = field(default_factory=lambda: _env("CATALOG_CONTAINER", "audio_catalog"))
    cool_after_days: float = field(default_factory=lambda: _env_float("COOL_AFTER_DAYS", 1))
    archive_after_days: float = field(default_factory=lambda: _env_float("ARCHIVE_AFTER_DAYS", 30))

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
    # Bearer-token auth scaffold (auth.py) — NOT enforced unless flipped on.
    #   off (default) | mock (require bearer, don't verify) | keycloak (verify JWKS)
    auth_mode: str = field(default_factory=lambda: _env("AUTH_MODE", "off"))
    kc_url: str = field(default_factory=lambda: _env("KC_URL", ""))
    kc_realm: str = field(default_factory=lambda: _env("KC_REALM", ""))
    kc_audience: str = field(default_factory=lambda: _env("KC_AUDIENCE", ""))

    host: str = field(default_factory=lambda: _env("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("PORT", 8080))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
