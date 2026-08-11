"""Archiver configuration (env prefix ``ARCHIVER_``)."""

from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass, field


def _env(name: str, default: str) -> str:
    return os.environ.get(f"ARCHIVER_{name}", default)


def _env_int(name: str, default: int) -> int:
    return int(_env(name, str(default)))


def _env_float(name: str, default: float) -> float:
    return float(_env(name, str(default)))


def _env_bool(name: str, default: bool) -> bool:
    """Strict bool parser for safety-sensitive configuration.

    A typo must never silently turn a durability invariant off. Whitespace is
    harmless; any value outside the explicit true/false sets fails startup.
    """
    raw = _env(name, "true" if default else "false").strip().lower()
    if raw in {"1", "true", "yes"}:
        return True
    if raw in {"0", "false", "no"}:
        return False
    raise ValueError(
        f"ARCHIVER_{name} must be one of true/false, 1/0, yes/no; got {raw!r}"
    )


def _env_json_string_set(name: str) -> frozenset[str]:
    raw = _env(name, "[]")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"ARCHIVER_{name} must be a JSON string array") from exc
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(f"ARCHIVER_{name} must be a JSON string array")
    normalized = [item.strip() for item in value]
    if len(normalized) != len(set(normalized)):
        raise ValueError(f"ARCHIVER_{name} must not contain duplicate aliases")
    return frozenset(normalized)


@dataclass
class RedisConfig:
    url: str = field(default_factory=lambda: _env("REDIS_URL", "redis://localhost:6379/0"))
    stream_key: str = field(default_factory=lambda: _env("REDIS_STREAM", "audio_bursts"))
    # Some deployments use a pre-vetted ring as their *main* stream rather than
    # EXTRA_STREAMS. Redis stream ids are local to each stream, so joining those
    # ids to audio_bursts' ``voice:<id>`` keys can pick up an unrelated verdict.
    # Declare such a main ring explicitly and archive it verbatim.
    main_bypass_voice: bool = field(
        default_factory=lambda: _env_bool("MAIN_BYPASS_VOICE", False))
    # Pre-vetted edge-detection event audio (Stillhouse `/v1/segments`). When set,
    # the archiver ALSO consumes this ring and archives it WITHOUT any voice logic
    # (already-detected drone audio). EMPTY (default) = feature off; the archiver
    # behaves exactly as before, so the new image is safe to deploy before enabling.
    segments_stream_key: str = field(default_factory=lambda: _env("SEGMENTS_STREAM", ""))
    # Extra rings to archive VERBATIM (no AST voice gate runs on them, so they
    # are treated like the segments ring: bypass_voice, never fail-closed-
    # stripped). The OCONUS split (2026-07-04) routes gov audio to
    # audio_bursts_owa and no-GPS stations to audio_bursts_hold — neither was
    # archived until this was added. Comma-separated; blank = none.
    extra_streams: tuple = field(default_factory=lambda: tuple(
        x.strip() for x in _env("EXTRA_STREAMS", "").split(",") if x.strip()))
    group: str = field(default_factory=lambda: _env("REDIS_GROUP", "archiver"))
    # Consumer name WITHIN the group. This must be unique per replica: a consumer
    # group tracks pending entries per consumer name, so two replicas sharing one
    # name share a PEL — each free to reclaim entries the other is actively
    # archiving, duplicating work on the same device-window. Default to the
    # hostname (unique per Container Apps replica) so scaling out is safe by
    # construction; an explicit REDIS_CONSUMER still wins for test/single pinning.
    consumer: str = field(
        default_factory=lambda: _env("REDIS_CONSUMER", "") or f"archiver-{socket.gethostname()}")
    block_ms: int = field(default_factory=lambda: _env_int("REDIS_BLOCK_MS", 5000))
    # Keep one XREADGROUP delivery strictly below the production archiver
    # headroom ceiling (100). A count equal to the ceiling makes the gate fail
    # during the unavoidable persist-before-ACK interval even when intake is
    # healthy and continuously progressing.
    batch_count: int = field(default_factory=lambda: _env_int("REDIS_BATCH_COUNT", 64))
    # Voice-verdict side-channel. voice_filter (a parallel audio_bursts consumer)
    # writes ``<verdict_prefix><msg_id>`` = "<0|1>:<score>" per burst; the archiver
    # joins it by stream entry id at flush. Must match voice_filter's AST_VERDICT_PREFIX.
    verdict_prefix: str = field(default_factory=lambda: _env("VERDICT_PREFIX", "voice:"))

    def __post_init__(self) -> None:
        if self.batch_count <= 0:
            raise ValueError("ARCHIVER_REDIS_BATCH_COUNT must be positive")
        if self.batch_count >= 100:
            raise ValueError(
                "ARCHIVER_REDIS_BATCH_COUNT must stay below the production "
                "100-pending headroom ceiling"
            )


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
    # Manifests live under a SEPARATE prefix so the FLAC's archive lifecycle
    # (which matches prod/ and sim/) never tiers them. They stay online forever
    # (Cool) so per-hour metadata is readable without rehydrating the audio.
    manifest_prefix: str = field(default_factory=lambda: _env("MANIFEST_PREFIX", "manifests"))
    manifest_tier: str = field(default_factory=lambda: _env("MANIFEST_TIER", "Cool"))
    # Durable pre-ACK outbox prefix — separate from prod/ + sim/ so their audio
    # lifecycle rules never touch staging. Its own rule may tier to Cool but must
    # never delete by age (see BlobStore.write_outbox).
    outbox_prefix: str = field(default_factory=lambda: _env("OUTBOX_PREFIX", "outbox"))


@dataclass
class CatalogConfig:
    """Cosmos audio catalog — one queryable doc per hourly FLAC blob. The fast
    'what audio exists, where, which tier' index so availability checks never
    walk the blob store or touch Archive. Passwordless (managed identity via
    DefaultAzureCredential + AZURE_CLIENT_ID). Disabled if no endpoint."""

    enabled: bool = field(default_factory=lambda: _env("CATALOG_ENABLED", "true").lower() == "true")
    endpoint: str = field(default_factory=lambda: _env("CATALOG_COSMOS_ENDPOINT", ""))
    database: str = field(default_factory=lambda: _env("CATALOG_COSMOS_DATABASE", "drone"))
    container: str = field(default_factory=lambda: _env("CATALOG_COSMOS_CONTAINER", "audio_catalog"))
    # Detections container (same DB) — read at archive time to decide whether to
    # keep a voice burst (a confirmed detection within the suppression window).
    detections_container: str = field(default_factory=lambda: _env("DETECTIONS_COSMOS_CONTAINER", "detections"))
    # Auto-enroll: the archiver already catalogs every archived device, so it
    # registers token-auth feeders (gov blob) into the signing registry's slots
    # container on first sight — keyless "known device" entries so they show in
    # the admin Registered tab. Comma-list of origins to auto-enroll (empty = off).
    slots_container: str = field(default_factory=lambda: _env("SLOTS_COSMOS_CONTAINER", "device_slots"))
    enroll_origins: frozenset = field(
        default_factory=lambda: frozenset(
            o.strip() for o in _env("AUTO_ENROLL_ORIGINS", "gov").split(",") if o.strip()))
    # Sim catalog docs self-expire (their blobs delete at ~48h); prod docs
    # persist as long as the audio (no TTL). 0 => no per-doc TTL.
    sim_ttl_seconds: int = field(default_factory=lambda: _env_int("CATALOG_SIM_TTL_SECONDS", 172800))
    # SoH embed: at flush, read the sensor's SoH heartbeats for the hour from the
    # `soh_history` container (same DB) and embed EVERY record into the manifest, so
    # an archived hour is self-describing — a cross-cloud blob copy carries the SoH
    # to refill a pipeline, and the audio's retention (not soh_history's Cosmos TTL)
    # governs how long the SoH survives. Single-partition range query on device_id.
    soh_history_container: str = field(default_factory=lambda: _env("COSMOS_SOH_HISTORY_CONTAINER", "soh_history"))
    soh_embed_enabled: bool = field(
        default_factory=lambda: _env("SOH_EMBED_ENABLED", "true").lower() in {"1", "true", "yes"})
    # Safety cap on embedded heartbeats per hour (a misconfigured sub-second SoH
    # interval could otherwise bloat a manifest). A hit is LOGGED, never silent.
    soh_max_records: int = field(default_factory=lambda: _env_int("SOH_MAX_RECORDS", 10000))


@dataclass
class BatchConfig:
    # Bucketing window. Real default is one clock hour (3600s). A bucket also
    # flushes if held open longer than max_open_seconds (covers low-traffic
    # devices and clean shutdown); set both small to exercise the path in tests.
    window_seconds: int = field(default_factory=lambda: _env_int("WINDOW_SECONDS", 3600))
    # Historical OWA data before the canonical layout cutover belongs in the
    # legacy hourly key even when it arrives late through Redis after the live
    # deployment has moved to 15-minute windows. Both values are zero by
    # default so non-OWA archivers retain the single-window behavior.
    pre_cutover_window_seconds: int = field(
        default_factory=lambda: _env_int("PRE_CUTOVER_WINDOW_SECONDS", 0)
    )
    partition_cutover_ms: int = field(
        default_factory=lambda: _env_int("PARTITION_CUTOVER_MS", 0)
    )
    # Hard decoded-PCM ceiling per canonical partition. Publication retains
    # existing + incoming FLAC while decoding and re-encoding their union, so a
    # compressed-byte limit alone does not bound process memory.
    max_archive_pcm_bytes: int = field(
        default_factory=lambda: _env_int(
            "MAX_ARCHIVE_PCM_BYTES", 256 * 1024 * 1024
        )
    )
    max_open_seconds: int = field(default_factory=lambda: _env_int("MAX_OPEN_SECONDS", 3900))
    flush_check_seconds: float = field(default_factory=lambda: _env_float("FLUSH_CHECK_SECONDS", 30.0))
    # Buckets due in one pass are independent objects (distinct device-window
    # blobs), so they publish concurrently. Serial flushing let one slow or
    # conflicted device-hour stall every other station's archive. Keep this <= the
    # blob client connection pool or the fan-out starves it.
    flush_concurrency: int = field(default_factory=lambda: _env_int("FLUSH_CONCURRENCY", 6))
    # Advisory cross-replica ownership of one device-window, held in Redis for the
    # duration of a flush. The blob hour-lease remains the correctness boundary;
    # this only stops two replicas doing the SAME encode+merge and then queueing on
    # that lease. A dead replica's claim expires with the TTL.
    window_claim_seconds: int = field(default_factory=lambda: _env_int("WINDOW_CLAIM_SECONDS", 180))
    window_claim_enabled: bool = field(
        default_factory=lambda: _env_bool("WINDOW_CLAIM_ENABLED", True))
    # Voice-suppression window: a voice-tagged burst is kept only if a confirmed
    # detection lands within ±this many seconds (same device). Also delays flush
    # by this much so a just-after detection has time to land before we decide.
    suppression_seconds: int = field(default_factory=lambda: _env_int("VOICE_SUPPRESSION_SECONDS", 60))
    # Fail-closed: a burst with NO voice verdict at flush (gate down, TTL expired,
    # or never scored) remains in the durable outbox and is retried; missing proof
    # can never authorize an irreversible privacy discard. Set false to fail-open
    # (treat un-scored as non-voice and archive it) only when preserving immediate
    # coverage outweighs the speech-leak risk.
    voice_fail_closed: bool = field(
        default_factory=lambda: _env("VOICE_FAIL_CLOSED", "true").lower() in {"1", "true", "yes"})

    def __post_init__(self) -> None:
        if self.window_seconds <= 0:
            raise ValueError("ARCHIVER_WINDOW_SECONDS must be positive")
        if self.partition_cutover_ms < 0:
            raise ValueError("ARCHIVER_PARTITION_CUTOVER_MS cannot be negative")
        if self.max_archive_pcm_bytes <= 0:
            raise ValueError("ARCHIVER_MAX_ARCHIVE_PCM_BYTES must be positive")
        if bool(self.pre_cutover_window_seconds) != bool(self.partition_cutover_ms):
            raise ValueError(
                "ARCHIVER_PRE_CUTOVER_WINDOW_SECONDS and "
                "ARCHIVER_PARTITION_CUTOVER_MS must be configured together"
            )
        if self.partition_cutover_ms:
            if self.pre_cutover_window_seconds <= 0:
                raise ValueError("pre-cutover archive window must be positive")
            if self.partition_cutover_ms % 3_600_000:
                raise ValueError("archive partition cutover must align to a UTC hour")


@dataclass
class Config:
    redis: RedisConfig = field(default_factory=RedisConfig)
    blob: BlobConfig = field(default_factory=BlobConfig)
    batch: BatchConfig = field(default_factory=BatchConfig)
    catalog: CatalogConfig = field(default_factory=CatalogConfig)
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))
    # Durable pre-ACK blob outbox: persist each read burst to blob BEFORE acking it,
    # so a crash before the hourly flush recovers audio from the outbox instead of the
    # (short-retention, MAXLEN-trimmed) Redis stream. This is the safe default:
    # disabling it explicitly restores the legacy ack-after-hourly-flush path and
    # makes recovery depend on Redis retaining the complete stream entry.
    outbox_enabled: bool = field(
        default_factory=lambda: _env_bool("OUTBOX_ENABLED", True))
    # Max concurrent outbox blob writes per intake batch. The persist fans out with
    # asyncio.gather; unbounded it stampedes the blob client's connection pool
    # (default 10 -> "connection pool is full" churn, worst on a big startup reclaim).
    # Keep this <= the pool so we never create more connections than it holds.
    outbox_write_concurrency: int = field(
        default_factory=lambda: _env_int("OUTBOX_WRITE_CONCURRENCY", 8))
    # How often to re-scan the outbox for stale un-compacted blobs a startup-only
    # recovery would miss (revision-handoff / hard-crash orphans). Only blobs past
    # the flush horizon are touched (see main._reconcile_outbox). Outbox lifecycle
    # may lower the storage tier, but must never delete: only the archiver can
    # prove an hourly commit or make an intentional privacy-policy discard.
    outbox_reconcile_seconds: int = field(
        default_factory=lambda: _env_int("OUTBOX_RECONCILE_SECONDS", 600))
    # Short-lived proof consumed by gov_receiver before deleting a source ZIP.
    # Each semantic burst is added only after its deterministic Blob outbox copy
    # exists. The source's complete set normally arrives within minutes; refresh
    # the TTL on every member so slow, paced multi-hour recordings remain covered.
    durability_receipt_prefix: str = field(
        default_factory=lambda: _env("DURABILITY_RECEIPT_PREFIX", "archive:durable:"))
    durability_receipt_ttl_seconds: int = field(
        default_factory=lambda: _env_int("DURABILITY_RECEIPT_TTL_SECONDS", 7200))
    # Migration interlock for entries already owned by a checksummed, retained
    # Blob source.  Disabled plus an empty allowlist is the universal-archiver
    # default.  Routing also validates every entry's immutable generation and
    # SHA-256; a bad/missing mode always takes the stream/outbox path.
    blob_source_skip_enabled: bool = field(
        default_factory=lambda: _env_bool("BLOB_SOURCE_SKIP_ENABLED", False))
    blob_source_allowlist: frozenset[str] = field(
        default_factory=lambda: _env_json_string_set("BLOB_SOURCE_ALLOWLIST_JSON"))
    # Origins whose audio is NEVER archived (acked + dropped, no blob/catalog).
    # Simulated data (origin=sim) is skipped by default — the "Sim" source is an
    # archive-prevention flag, not real audio to keep. Comma-separated; detection
    # still runs on these, only the archive write is skipped.
    skip_origins: frozenset = field(
        default_factory=lambda: frozenset(
            o.strip() for o in _env("SKIP_ORIGINS", "sim").split(",") if o.strip()))

    def __post_init__(self) -> None:
        if self.blob_source_skip_enabled and not self.blob_source_allowlist:
            raise ValueError(
                "ARCHIVER_BLOB_SOURCE_SKIP_ENABLED requires a non-empty "
                "ARCHIVER_BLOB_SOURCE_ALLOWLIST_JSON"
            )
