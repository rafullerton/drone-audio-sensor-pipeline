"""Ingest configuration (env prefix ``INGEST_``)."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field

log = logging.getLogger("ingest.config")


def _env(name: str, default: str) -> str:
    return os.environ.get(f"INGEST_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_bool(name: str, default: bool) -> bool:
    return _env(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    # Data plane (Redis) — same stream the simulator writes.
    redis_url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    stream_key: str = field(default_factory=lambda: _env("REDIS_STREAM", "audio_bursts"))
    maxlen: int = field(default_factory=lambda: _env_int("REDIS_MAXLEN", 2000))

    # OWA site→ring routing. A site is EITHER Quad OR OWA: bursts whose
    # (server-stamped) site is in INGEST_OWA_SITES (csv) are XADDed to the OWA
    # ring (`audio_bursts_owa`, consumed by the Thrifty pipeline → detections
    # direct) instead of `audio_bursts` (the Angels Envy/GANON quad cascade).
    # Empty (default) = no OWA sites; everything flows to the quad ring.
    owa_stream_key: str = field(default_factory=lambda: _env("OWA_STREAM", "audio_bursts_owa"))
    owa_sites_raw: str = field(default_factory=lambda: _env("OWA_SITES", ""))
    owa_sites: frozenset = field(default_factory=frozenset)

    # ---- Edge-detection plane (Stillhouse) — bypasses the cascade -----------
    # `/v1/detections` accepts a signed edge detection message (the phone already
    # decided): written to the `detections` stream (→ tak_publisher → TAK) and
    # mirrored to Cosmos (→ admin), with NO detector/validator/voice. `/v1/segments`
    # accepts pre-vetted audio segments (the event audio behind a detection):
    # XADDed to `audio_segments`, a ring NOTHING but the archiver consumes — so it
    # is bypass-by-construction (no detector, Specter, resampler, or voice gate
    # reads it). Both default ON but harmless until a device posts to them.
    detections_stream: str = field(default_factory=lambda: _env("DETECTIONS_STREAM", "detections"))
    detections_maxlen: int = field(default_factory=lambda: _env_int("DETECTIONS_MAXLEN", 10000))
    segments_stream_key: str = field(default_factory=lambda: _env("SEGMENTS_STREAM", "audio_segments"))
    segments_maxlen: int = field(default_factory=lambda: _env_int("SEGMENTS_MAXLEN", 2000))
    # Magnetometer frames (Gauger GG 1.22+): a 50 Hz 3-axis time series, NOT audio.
    # Written straight to Blob beside the audio archive under its own top-level
    # prefix — see mag_store.py. No Redis ring: at ~7.6 KB and 25 frames/minute
    # fleet-wide there is nothing to buffer, and a ring would only add memory
    # pressure to a shared instance plus a consumer to build. Cosmos keeps the SoH
    # telemetry (the mag* health fields ride the normal heartbeat); the waveform
    # bulk (~8.2 GB/month) stays in Blob where it is ~10x cheaper per GB.
    #
    # Account/key are the SAME archive storage the OTA proxy already reads, so no
    # new credential is required — point MAG_STORAGE_KEY at the existing secret.
    mag_storage_account: str = field(default_factory=lambda: _env("MAG_STORAGE_ACCOUNT", ""))
    mag_storage_key: str = field(default_factory=lambda: _env("MAG_STORAGE_KEY", ""))
    mag_container: str = field(default_factory=lambda: _env("MAG_CONTAINER", "audio"))
    mag_prefix: str = field(default_factory=lambda: _env("MAG_PREFIX", "mag"))
    mag_blob_suffix: str = field(
        default_factory=lambda: _env("MAG_BLOB_SUFFIX", "core.usgovcloudapi.net"))
    # Magnetometer anomaly events -> Cosmos ONLY (no Redis ring, no blob): the
    # waveform is already durable in blob and this is a small derived summary.
    mag_anomaly_enabled: bool = field(default_factory=lambda: _env_bool("MAG_ANOMALY_ENABLED", True))
    mag_anomaly_threshold_ut: float = field(
        default_factory=lambda: float(_env("MAG_ANOMALY_THRESHOLD_UT", "1.5")))
    mag_anomaly_baseline_s: float = field(
        default_factory=lambda: float(_env("MAG_ANOMALY_BASELINE_S", "10")))
    mag_anomaly_min_event_ms: int = field(
        default_factory=lambda: _env_int("MAG_ANOMALY_MIN_EVENT_MS", 100))
    # Publish gate on an event's PEAK. Separate from the threshold, which sets the
    # event's EXTENT -- raising the threshold instead collapses duration and the
    # min-duration check then drops strong events (see mag_anomaly.MIN_PEAK_UT).
    mag_anomaly_min_peak_ut: float = field(
        default_factory=lambda: float(_env("MAG_ANOMALY_MIN_PEAK_UT", "2.4")))
    # Label edge detections carry into the `detections` schema (distinct from the
    # cloud validators Phantom/Specter so admin/TAK can tell it came from the phone).
    edge_validator_name: str = field(default_factory=lambda: _env("EDGE_VALIDATOR_NAME", "Cask"))
    edge_detection_model: str = field(default_factory=lambda: _env("EDGE_DETECTION_MODEL", "bonded-edge-ganon"))
    # Cosmos `detections` container for the admin mirror (same db as the registry).
    cosmos_detections_container: str = field(default_factory=lambda: _env("COSMOS_DETECTIONS_CONTAINER", "detections"))
    edge_detection_ttl_s: int = field(default_factory=lambda: _env_int("EDGE_DETECTION_TTL_S", 31_536_000))

    # Auth — PER-DEVICE bearer tokens.
    #   INGEST_AUTH_TOKENS = JSON map {token: owner}. A phone's token authorizes
    #     ONLY POSTs whose x-device-id == owner (a leaked phone token can't
    #     impersonate another device). owner "*" is a GATEWAY token valid for any
    #     x-device-id — for fan-out feeders (shaw_bridge/webcam_bridge POST under
    #     many station ids through one process).
    #   INGEST_AUTH_TOKEN = legacy single shared token; folded in as a "*" gateway
    #     token for back-compat. Empty + empty map = auth disabled (dev only).
    auth_token: str = field(default_factory=lambda: _env("AUTH_TOKEN", ""))
    auth_tokens_raw: str = field(default_factory=lambda: _env("AUTH_TOKENS", ""))
    # Built in __post_init__: {token: owner}. Never logged (values are secrets).
    auth_tokens: dict = field(default_factory=dict)

    # Server-side device -> {site, origin}. Site + origin are SERVER info: a
    # phone no longer sends x-site / x-origin (a captured device must not reveal
    # which site/mission it serves), so ingest stamps them here, keyed by the
    # (codeword) device id. INGEST_DEVICE_MAP = JSON {device_id: {"site": ...,
    # "origin": ...}} (either key optional). A device IN the map is server-
    # authoritative (client x-site/x-origin ignored); a device NOT in the map
    # (sim, shaw_bridge/webcam feeders that legitimately send their own) falls
    # back to the client headers. Trailing-* device keys act as a prefix.
    device_map_raw: str = field(default_factory=lambda: _env("DEVICE_MAP", ""))
    device_map: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        tokens: dict[str, str] = {}
        if self.auth_token:
            tokens[self.auth_token] = "*"  # legacy single token -> gateway
        if self.auth_tokens_raw:
            try:
                for tok, owner in json.loads(self.auth_tokens_raw).items():
                    if tok:
                        tokens[str(tok)] = str(owner)
            except (ValueError, AttributeError) as e:
                log.error("INGEST_AUTH_TOKENS is not a valid JSON object: %s", e)
        self.auth_tokens = tokens

        dmap: dict[str, dict] = {}
        if self.device_map_raw:
            try:
                for dev, info in json.loads(self.device_map_raw).items():
                    if dev and isinstance(info, dict):
                        dmap[str(dev)] = {k: str(v) for k, v in info.items()
                                          if k in ("site", "origin")}
            except (ValueError, AttributeError) as e:
                log.error("INGEST_DEVICE_MAP is not a valid JSON object: %s", e)
        self.device_map = dmap
        self.enforce_signed_prefixes = [p.strip() for p in self.enforce_prefixes_raw.split(",")
                                        if p.strip()]
        self.owa_sites = frozenset(
            s.strip() for s in self.owa_sites_raw.split(",") if s.strip())

    def stream_for_site(self, site: str) -> str | None:
        """Ring override for a burst: the OWA stream when the site is an OWA
        site, else None (publish to the default quad stream)."""
        return self.owa_stream_key if site and site in self.owa_sites else None

    def must_sign(self, device_id: str) -> bool:
        """A burst from this device MUST carry a valid signature (else 401)."""
        if self.require_signature:
            return True
        return any(device_id.startswith(p) for p in self.enforce_signed_prefixes)

    def site_origin_for(self, device_id: str, x_site: str | None,
                        x_origin: str | None) -> tuple[str, str]:
        """Resolve (site, origin) for a burst. A mapped device is server-
        authoritative; otherwise fall back to the client-sent headers."""
        info = self.device_map.get(device_id)
        if info is None:  # trailing-* prefix entries (e.g. a gateway fleet)
            for dev, i in self.device_map.items():
                if dev.endswith("*") and device_id.startswith(dev[:-1]):
                    info = i
                    break
        if info is not None:
            return info.get("site", x_site or ""), info.get("origin", x_origin or "device")
        # Codeword-derived site: phone ids are <CODEWORD>-<NNN> and never carry a
        # site label — derive it server-side so bursts/segments/edge detections
        # from an unmapped phone are still stamped (GRANITE-005 segments were
        # landing with site="").
        from .codewords import SITE_CODEWORDS
        for site_name, cw in SITE_CODEWORDS.items():
            if device_id.startswith(cw + "-"):
                return site_name, (x_origin or "device")
        return x_site or "", x_origin or "device"

    # Reject absurd payloads early. A 5s 16kHz FLAC burst is ~80-160 KB; cap
    # generously so a misbehaving client can't push huge bodies into Redis.
    max_body_bytes: int = field(default_factory=lambda: _env_int("MAX_BODY_BYTES", 2_000_000))

    # Device-signature verification (§6). VERIFY_SIGNATURE turns on JWS checking
    # when an X-Device-JWS is present (and a registry is wired); REQUIRE_SIGNATURE
    # additionally rejects unsigned phone traffic (the post-cutover state). A
    # present-but-INVALID signature is always 401 regardless of REQUIRE.
    verify_signature: bool = field(default_factory=lambda: _env_bool("VERIFY_SIGNATURE", False))
    require_signature: bool = field(default_factory=lambda: _env_bool("REQUIRE_SIGNATURE", False))
    # PER-ORIGIN enforce: device-id prefixes that MUST carry a valid signature
    # (e.g. "GRANITE-" = the signed phone fleet) while token-auth feeders
    # (ARGOS-SH* Shaw gateway, webcam) keep flowing unsigned. Comma-separated.
    # require_signature=True still enforces globally. Empty => prefix enforce off.
    enforce_prefixes_raw: str = field(default_factory=lambda: _env("ENFORCE_SIGNED_PREFIXES", ""))
    enforce_signed_prefixes: list = field(default_factory=list)

    # Atomic replay/dedup (§6). Sizes must outlast gateway buffering/retry reorder.
    revoked_set: str = field(default_factory=lambda: _env("REVOKED_SET", "revoked_kids"))
    dedup_prefix: str = field(default_factory=lambda: _env("DEDUP_PREFIX", "dedup:msgid:"))
    seq_prefix: str = field(default_factory=lambda: _env("SEQ_PREFIX", "seq:"))
    msgid_ttl_ms: int = field(default_factory=lambda: _env_int("MSGID_TTL_MS", 600_000))
    seq_ttl_ms: int = field(default_factory=lambda: _env_int("SEQ_TTL_MS", 3_600_000))
    replay_window: int = field(default_factory=lambda: _env_int("REPLAY_WINDOW", 256))
    # Per-device Barrel Proof (signature) state for the admin Sensors stoplight.
    keystate_hash: str = field(default_factory=lambda: _env("KEYSTATE_HASH", "sensors:keystate"))
    # Signed SoH (battery/temp/charging/RSSI) — the IoT-twin SoH replacement.
    soh_hash: str = field(default_factory=lambda: _env("SOH_HASH", "sensors:soh"))
    # Per-device delivery latency (received_ms - captured_ms) for the admin — makes
    # "odd latency" visible; a NEGATIVE value flags a device clock running ahead.
    latency_hash: str = field(default_factory=lambda: _env("LATENCY_HASH", "sensors:latency"))

    # Device registry (Cosmos). When COSMOS_ENDPOINT is set, ingest builds a
    # CosmosDeviceRegistry (passwordless via DefaultAzureCredential) -> a
    # CachedKeyResolver for the hot path. Empty => verification stays inert.
    cosmos_endpoint: str = field(default_factory=lambda: _env("COSMOS_ENDPOINT", ""))
    cosmos_database: str = field(default_factory=lambda: _env("COSMOS_DATABASE", "drone"))
    cosmos_slots_container: str = field(default_factory=lambda: _env("COSMOS_SLOTS_CONTAINER", "device_slots"))
    cosmos_keys_container: str = field(default_factory=lambda: _env("COSMOS_KEYS_CONTAINER", "device_keys"))
    # Per-device operational config (the IoT-twin-`desired` replacement): the admin
    # writes {capture_enabled, soh_interval_s, config_version}, the device reads it
    # Azure-signed via /v1/device-config. Missing doc => defaults (capture on).
    cosmos_config_container: str = field(default_factory=lambda: _env("COSMOS_CONFIG_CONTAINER", "device_config"))
    # Pending enrollments (manual-approval queue) for the admin "accept phones" page.
    cosmos_pending_container: str = field(default_factory=lambda: _env("COSMOS_PENDING_CONTAINER", "pending_enrollments"))
    # SoH history time series (one doc per verified /v1/soh heartbeat; 90-day
    # container TTL). Empty name => history off (Redis latest-value still writes).
    cosmos_soh_history_container: str = field(default_factory=lambda: _env("COSMOS_SOH_HISTORY_CONTAINER", "soh_history"))
    cosmos_mag_anomalies_container: str = field(default_factory=lambda: _env("COSMOS_MAG_ANOMALIES_CONTAINER", "mag_anomalies"))
    key_cache_ttl_s: float = field(default_factory=lambda: float(_env("KEY_CACHE_TTL_S", "60")))
    # User-assigned managed identity client id for DefaultAzureCredential (the
    # shared drone-audio-ingest-id). Empty => system-assigned / az-CLI fallback.
    managed_identity_client_id: str = field(default_factory=lambda: _env("MANAGED_IDENTITY_CLIENT_ID", ""))

    # ---- OTA APK proxy (/v1/ota-apk) ---------------------------------------
    # Some roaming phones (Patrick R&D) reach THIS ingest host but not the blob
    # storage host, so the SAS download in their OTA descriptor never completes.
    # When OTA_PROXY_SECRET is set, ingest serves the APK from the reachable host:
    # ota_converge signs a short-lived URL (HMAC over blob:expiry) pointing here,
    # and this route validates the token and streams the blob server-side.
    # Empty secret => route disabled (404), no behavior change.
    ota_proxy_secret: str = field(default_factory=lambda: _env("OTA_PROXY_SECRET", ""))
    ota_storage_account: str = field(default_factory=lambda: _env("OTA_STORAGE_ACCOUNT", ""))
    ota_storage_key: str = field(default_factory=lambda: _env("OTA_STORAGE_KEY", ""))
    ota_apks_container: str = field(default_factory=lambda: _env("OTA_APKS_CONTAINER", "apks"))
    ota_blob_suffix: str = field(default_factory=lambda: _env("OTA_BLOB_SUFFIX", "core.usgovcloudapi.net"))

    # Enrollment (/v1/enrollment/*). Mounted when ENROLLMENT_ENABLED and an Azure
    # config-signing key is available. The signing key is a PEM here for R&D;
    # production should source it from Key Vault (a Key Vault ref is a TODO).
    enrollment_enabled: bool = field(default_factory=lambda: _env_bool("ENROLLMENT_ENABLED", False))
    azure_signing_key_pem: str = field(default_factory=lambda: _env("AZURE_SIGNING_KEY_PEM", ""))
    challenge_ttl_s: float = field(default_factory=lambda: float(_env("CHALLENGE_TTL_S", "300")))
    config_version: int = field(default_factory=lambda: _env_int("CONFIG_VERSION", 1))
    # Key validity policy: a registered/rotated key expires after this many seconds
    # (server-authoritative; device may request shorter). 0 = no expiry.
    key_ttl_s: int = field(default_factory=lambda: _env_int("KEY_TTL_S", 7200))

    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
