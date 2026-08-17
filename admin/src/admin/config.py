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
    # Shared secret for the Pipeline Status report-ingest endpoint (the operator's
    # 30-min cron POSTs reports with this token). Empty -> ingest disabled.
    report_token: str = field(default_factory=lambda: _env("REPORT_TOKEN", ""))
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    recent_window_seconds: int = field(default_factory=lambda: _env_int("RECENT_WINDOW_SECONDS", 86400))
    recent_limit: int = field(default_factory=lambda: _env_int("RECENT_LIMIT", 200))
    # Org/site-scoped viewers get a much larger recent() cap. The base limit is
    # applied fleet-wide BEFORE the visibility filter, so a small cap starves a
    # scoped user (their org's detections are a needle in the fleet's recent set).
    # Bounded by the time window — only wide windows actually fetch this many.
    scoped_recent_limit: int = field(default_factory=lambda: _env_int("SCOPED_RECENT_LIMIT", 20000))

    cosmos_endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", ""))
    cosmos_database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "drone"))
    cosmos_container: str = field(default_factory=lambda: _env("COSMOS_CONTAINER", "detections"))
    # Per-device operational config the phone reads via signed /v1/device-config
    # (the IoT-twin-`desired` replacement). The admin writes capture_enabled here.
    cosmos_config_container: str = field(default_factory=lambda: _env("COSMOS_CONFIG_CONTAINER", "device_config"))
    # Signing registry (the IoT-Hub-registry replacement for the Registered tab).
    cosmos_slots_container: str = field(default_factory=lambda: _env("COSMOS_SLOTS_CONTAINER", "device_slots"))
    cosmos_keys_container: str = field(default_factory=lambda: _env("COSMOS_KEYS_CONTAINER", "device_keys"))
    # Pending-enrollment queue backing the "accept phones" page.
    cosmos_pending_container: str = field(default_factory=lambda: _env("COSMOS_PENDING_CONTAINER", "pending_enrollments"))
    # SoH history time series (ingest writes one doc per /v1/soh heartbeat).
    cosmos_soh_history_container: str = field(default_factory=lambda: _env("COSMOS_SOH_HISTORY_CONTAINER", "soh_history"))
    # Ambient (2 m air temp) history, written hourly by the ambient-filler Job:
    # per-sensor + per-site docs (partition /device_id), read to plot Δ-above-ambient
    # over a historic window on the SOH graph.
    cosmos_ambient_container: str = field(default_factory=lambda: _env("COSMOS_AMBIENT_CONTAINER", "ambient_history"))
    # Site-Tracker metadata per sensor (device_id -> phone/hardware/azimuth/status),
    # loaded from the external Site Tracker CSV by scripts/load_sensor_meta.py.
    cosmos_sensor_meta_container: str = field(default_factory=lambda: _env("COSMOS_SENSOR_META_CONTAINER", "sensor_meta"))
    # Magnetometer anomaly events written by ingest (partition /device_id, 365d
    # TTL). Defaulted rather than required, so no env change is needed to turn
    # the panel on — the container is in the account admin already reads.
    cosmos_mag_anomalies_container: str = field(default_factory=lambda: _env("COSMOS_MAG_ANOMALIES_CONTAINER", "mag_anomalies"))

    # ---- devices source ----
    # "local" (derive from recent detections — dev) or "iothub" (prod).
    devices_source: str = field(default_factory=lambda: _env("DEVICES_SOURCE", "local"))
    iothub_connection_string: str = field(default_factory=lambda: _env("IOTHUB_CONNECTION_STRING", ""))

    # IoT-identity -> data-plane codeword alias. The IoT Hub identity keeps its
    # real name (the management/recovery anchor), but the phone's DATA-plane id
    # (bursts, heartbeat, detections) is now a site codeword (GRANITE-003). The
    # Registered/SoH view queries IoT twins (keyed by the IoT identity), so
    # without this map its rows wouldn't match the codeword-keyed Sensors/
    # detections rows and the SoH join would miss. ADMIN_DEVICE_ALIAS = JSON
    # {iot_identity: codeword}; display uses the codeword, lifecycle actions map
    # back to the IoT identity.
    device_alias_raw: str = field(default_factory=lambda: _env("DEVICE_ALIAS", ""))
    device_alias: dict = field(default_factory=dict)          # iot_identity -> codeword
    device_alias_reverse: dict = field(default_factory=dict)  # codeword -> iot_identity

    def __post_init__(self) -> None:
        import json
        try:
            m = json.loads(self.device_alias_raw) if self.device_alias_raw else {}
        except (ValueError, AttributeError):
            m = {}
        self.device_alias = {str(k): str(v) for k, v in m.items()}
        self.device_alias_reverse = {v: k for k, v in self.device_alias.items()}

    # ---- dashboard tuning (SoH cadence is 60s, so thresholds are 3x/10x) ----
    stale_warning_seconds: int = field(default_factory=lambda: _env_int("STALE_WARNING_SECONDS", 180))
    stale_offline_seconds: int = field(default_factory=lambda: _env_int("STALE_OFFLINE_SECONDS", 600))
    # Hide stray one-off test senders from the Sensors page: a device that is
    # OFFLINE *and* has delivered fewer than this many lifetime bursts (real
    # sensors send thousands; a manual ingest probe a handful, e.g. WEBCAM-PROBE).
    # Their Redis heartbeat lingers forever otherwise. 0 = never prune.
    stray_prune_min_bursts: int = field(default_factory=lambda: _env_int("STRAY_PRUNE_MIN_BURSTS", 100))
    # Retire dead phones/on-device sensors from the lists: a `device` (phone / edge,
    # NOT a gov/argos station) OFFLINE longer than this drops off entirely — even
    # with a huge lifetime burst count that the stray-prune ignores — so a renamed
    # or decommissioned handset stops lingering. Stations stay visible when down
    # (you want to see the outage). Default 14 days. 0 = never age out.
    device_ageout_seconds: int = field(default_factory=lambda: _env_int("DEVICE_AGEOUT_SECONDS", 14 * 24 * 3600))
    # Per-device audio-delivery heartbeat hashes (written by the AST gate). The
    # Sensors page reads these — liveness from delivered audio, not detections.
    heartbeat_hash: str = field(default_factory=lambda: _env("HEARTBEAT_HASH", "sensors:audio"))
    heartbeat_count_hash: str = field(default_factory=lambda: _env("HEARTBEAT_COUNT_HASH", "sensors:audio_count"))
    recent_detection_red_seconds: int = field(
        default_factory=lambda: _env_int("RECENT_DETECTION_RED_SECONDS", 300)
    )

    # ---- auth ----
    # When true, every request must resolve to a provisioned, enabled user
    # (Entra via Easy Auth header, OR a local session cookie). False = R&D: an
    # unauthenticated caller is treated as an anonymous admin who sees all sites.
    require_auth: bool = field(default_factory=lambda: _env_bool("REQUIRE_AUTH", False))

    # users store (credential vault + email->sites authorization map). Cosmos in
    # prod (same account/identity as detections); a JSON file for local dev.
    users_container: str = field(default_factory=lambda: _env("USERS_CONTAINER", "users"))
    users_file: str = field(default_factory=lambda: _env("USERS_FILE", "/tmp/admin_users.json"))
    # audit trail of auth + user-admin actions (Cosmos in prod; log-only in dev).
    audit_container: str = field(default_factory=lambda: _env("AUDIT_CONTAINER", "audit"))
    audit_ttl_seconds: int = field(default_factory=lambda: _env_int("AUDIT_TTL_SECONDS", 31_536_000))  # 1y

    # Local-session cookie signing secret. MUST be set (Key Vault / env) in prod;
    # rotating it invalidates all local sessions. The dev fallback is NON-secret.
    session_secret: str = field(default_factory=lambda: _env("SESSION_SECRET", "dev-insecure-change-me"))
    session_max_age_seconds: int = field(default_factory=lambda: _env_int("SESSION_MAX_AGE_SECONDS", 28_800))  # 8h
    session_idle_seconds: int = field(default_factory=lambda: _env_int("SESSION_IDLE_SECONDS", 3_600))  # 1h idle
    # Secure cookie attributes. cookie_secure=false only for local http dev.
    cookie_secure: bool = field(default_factory=lambda: _env_bool("COOKIE_SECURE", True))

    # Login throttle / lockout (single-factor SCIF logins need brute-force guard).
    login_max_failures: int = field(default_factory=lambda: _env_int("LOGIN_MAX_FAILURES", 5))
    login_window_seconds: int = field(default_factory=lambda: _env_int("LOGIN_WINDOW_SECONDS", 900))
    login_lock_seconds: int = field(default_factory=lambda: _env_int("LOGIN_LOCK_SECONDS", 900))

    # Dev-only tooling gate. Default OFF = prod-safe: the Track Sim (fabricates
    # detections into the SAME Cosmos the operator reads) and the tracks-clear
    # reset are registered ONLY when on. NOTE the ADMIN_ prefix (see _env): the
    # real env var is ADMIN_DEV_TOOLS. Set ADMIN_DEV_TOOLS=1 on a developer
    # deployment; leave it unset for a production one.
    dev_tools: bool = field(default_factory=lambda: _env_bool("DEV_TOOLS", False))

    # ---- Replay tab (on-demand GANON over a device's archived audio) ----
    # Default OFF for prod (opt-in analyst/dev feature); set ADMIN_REPLAY_ENABLED=1 to expose.
    replay_enabled: bool = field(default_factory=lambda: _env_bool("REPLAY_ENABLED", False))
    replay_pkg_root: str = field(default_factory=lambda: _env("REPLAY_PKG_ROOT", "/app/ganon_v4_pkg"))
    replay_python: str = field(default_factory=lambda: _env("REPLAY_PYTHON", "python"))
    replay_catalog_container: str = field(default_factory=lambda: _env("REPLAY_CATALOG_CONTAINER", "audio_catalog"))
    # Navi runs a different GANON engine (local_white), staged separately.
    replay_navi_pkg_root: str = field(default_factory=lambda: _env("REPLAY_NAVI_PKG_ROOT", ""))
    # Theoretical max range at which this magnetometer could see an anomaly. A
    # dipole falls off as 1/r^3, so the usable radius is small and fixed by the
    # sensor, not the site — but it is an ASSUMPTION, so it is tunable rather than
    # hardcoded into the drawing.
    mag_range_m: float = field(default_factory=lambda: float(_env("MAG_RANGE_M", "10")))
    # Availability tab: age-derived tier fallback when a catalog doc has no
    # stored `tier` (matches the storage lifecycle: Hot<1d, Cool<30d, else Archive).
    cool_after_days: float = field(default_factory=lambda: float(_env("COOL_AFTER_DAYS", "1")))
    archive_after_days: float = field(default_factory=lambda: float(_env("ARCHIVE_AFTER_DAYS", "30")))
    # Availability "Live" stage: the live audio stream + how many recent bursts to
    # scan (bounded — each burst carries ~100 KB of FLAC, so this caps page-load I/O).
    live_stream: str = field(default_factory=lambda: _env("LIVE_STREAM", "audio_bursts"))
    # The OWA/OCONUS ring split off from audio_bursts (gov overseas feeds) and the
    # hold ring (no-position, archive-only stations) are SEPARATE Redis streams —
    # the Live availability tier must scan them too or every OWA/hold device is
    # invisible until the hourly archive flush. "" disables either.
    live_owa_stream: str = field(default_factory=lambda: _env("LIVE_OWA_STREAM", "audio_bursts_owa"))
    live_hold_stream: str = field(default_factory=lambda: _env("LIVE_HOLD_STREAM", "audio_bursts_hold"))
    # Edge-detection event audio (Stillhouse /v1/segments) lives on its own ring
    # that bypasses the cascade — the Live availability tier must scan it too or
    # edge audio is invisible until the hourly archive flush. "" disables.
    live_segments_stream: str = field(default_factory=lambda: _env("LIVE_SEGMENTS_STREAM", "audio_segments"))
    live_scan: int = field(default_factory=lambda: _env_int("LIVE_SCAN", 500))
    # TAK tab: the Redis stream the tak_receiver XADDs parsed CoT events to.
    cot_stream: str = field(default_factory=lambda: _env("COT_STREAM", "cot_received"))
    # TAK tab kill-switch — set ADMIN_TAK_ENABLED=0 to take the (currently broken)
    # TAK page + its poll API down and hide the nav link. Flip to 1 when fixed.
    tak_enabled: bool = field(default_factory=lambda: _env_bool("TAK_ENABLED", True))
    # Detections map: raster tile URL (Leaflet is vendored locally; markers plot
    # even if tiles are egress-blocked). Point at a Gov/internal tile server in a
    # SCIF. Center/zoom seed the view before fitting to markers.
    map_tile_url: str = field(default_factory=lambda: _env(
        "MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"))
    map_tile_attribution: str = field(default_factory=lambda: _env("MAP_TILE_ATTRIBUTION", "© OpenStreetMap"))
    map_default_lat: float = field(default_factory=lambda: float(_env("MAP_DEFAULT_LAT", "39.5")))
    map_default_lon: float = field(default_factory=lambda: float(_env("MAP_DEFAULT_LON", "-98.35")))
    map_default_zoom: float = field(default_factory=lambda: float(_env("MAP_DEFAULT_ZOOM", "4")))
    # Live Map page poll cadence (sensor status + new detections). Kept < the 10 s
    # detection-ring hold so an ongoing detection refreshes before the ring decays.
    map_poll_seconds: int = field(default_factory=lambda: _env_int("MAP_POLL_SECONDS", 5))
    replay_blob_container: str = field(default_factory=lambda: _env("REPLAY_BLOB_CONTAINER", "audio"))
    # Ceiling on one Availability audio export, as DECODED WAV megabytes. An hour of
    # 16 kHz mono is ~115 MB and a day is ~2.7 GB, so an unbounded multi-select is a
    # trivial way to ask for a request that cannot finish. The UI shows the estimate
    # before the click; this refuses the ones that would not complete.
    audio_export_max_mb: int = field(default_factory=lambda: _env_int("AUDIO_EXPORT_MAX_MB", 1024))
    # Cap on cells per request too — the selection travels in the query string.
    audio_export_max_hours: int = field(default_factory=lambda: _env_int("AUDIO_EXPORT_MAX_HOURS", 200))
    replay_blob_account_url: str = field(default_factory=lambda: _env("REPLAY_BLOB_ACCOUNT_URL", ""))
    replay_blob_connection_string: str = field(default_factory=lambda: _env("REPLAY_BLOB_CONNECTION_STRING", ""))
    replay_ganon_config: str = field(default_factory=lambda: _env("REPLAY_GANON_CONFIG", "ganon_config_8.2s.json"))
    replay_max_hours: float = field(default_factory=lambda: float(_env("REPLAY_MAX_HOURS", "3")))
    replay_max_concurrent: int = field(default_factory=lambda: _env_int("REPLAY_MAX_CONCURRENT", 2))
    replay_timeout_s: int = field(default_factory=lambda: _env_int("REPLAY_TIMEOUT_S", 1800))

    host: str = field(default_factory=lambda: _env("HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: _env_int("PORT", 8080))
    refresh_seconds: int = field(default_factory=lambda: _env_int("REFRESH_SECONDS", 30))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
