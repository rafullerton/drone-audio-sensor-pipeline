"""Fail-closed Blob Finalizer runtime configuration."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum


class FinalizerMode(str, Enum):
    DISABLED = "disabled"
    SHADOW = "shadow"
    ACTIVE = "active"


def _bool(name: str, default: bool) -> bool:
    value = os.environ.get(name, "true" if default else "false").strip().lower()
    if value in {"1", "true", "yes"}:
        return True
    if value in {"0", "false", "no"}:
        return False
    raise ValueError(f"{name} must be true/false, 1/0, or yes/no")


def _integer(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


def _floating(name: str, default: float) -> float:
    return float(os.environ.get(name, str(default)))


def _allowlist(name: str) -> tuple[str, ...]:
    raw = os.environ.get(name, "[]")
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{name} must be a JSON string array") from exc
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise ValueError(f"{name} must be a JSON string array")
    return tuple(sorted(set(item.strip() for item in value)))


@dataclass(frozen=True)
class FinalizerConfig:
    mode: FinalizerMode = FinalizerMode.DISABLED
    source_allowlist: tuple[str, ...] = ()
    live_window_ms: int = 1_800_000
    max_future_skew_ms: int = 300_000
    live_demotion_enabled: bool = False
    redis_rate_per_second: float = 2.0
    redis_batch_size: int = 8
    redis_max_inflight: int = 8
    voice_threshold: float = 0.5
    worker_lease_ms: int = 180_000
    # Empty periods have no canonical catalog row from which to recover the
    # historical partition width.  A worker must therefore be told, explicitly,
    # which legacy layout to use for a pure hole.  ``0`` is intentionally not a
    # default: enabled workers fail configuration validation until operators
    # attest the source's layout.  A UTC-hour-aligned cutover may switch the
    # fallback for holes after a known migration boundary.
    archive_hole_window_seconds: int = 0
    archive_partition_cutover_ms: int = 0
    archive_post_cutover_window_seconds: int = 0
    # Quad and hold streams retain the hourly archive contract even after OWA's
    # layout migration.  Keep their pure-hole policy separate so an empty
    # post-cutover clock hour cannot inherit OWA's 15-minute fallback.
    archive_non_owa_hole_window_seconds: int = 0
    delete_landing_enabled: bool = False
    # Source deletion is intentionally narrower than ingestion.  Operators
    # must name an exact immutable source ledger key for a canary, or explicitly
    # opt into the full proven backlog with the literal ``*`` sentinel.
    delete_source_allowlist: tuple[str, ...] = ()
    tier_recovery_enabled: bool = False
    catalog_required: bool = True
    soh_required: bool = True

    def __post_init__(self) -> None:
        if self.live_window_ms <= 0 or self.max_future_skew_ms < 0:
            raise ValueError("invalid live timestamp policy")
        if self.redis_rate_per_second <= 0:
            raise ValueError("Redis rate must be positive")
        if self.redis_batch_size < 1 or self.redis_max_inflight < 1:
            raise ValueError("Redis admission bounds must be positive")
        if not 0 <= self.voice_threshold <= 1:
            raise ValueError("voice threshold must be between zero and one")
        if self.worker_lease_ms <= 0:
            raise ValueError("worker lease must be positive")
        valid_archive_windows = {900, 3600}
        if self.mode is not FinalizerMode.DISABLED:
            if self.archive_hole_window_seconds not in valid_archive_windows:
                raise ValueError(
                    "enabled mode requires an explicit 900- or 3600-second "
                    "archive hole window"
                )
            if self.archive_non_owa_hole_window_seconds not in valid_archive_windows:
                raise ValueError(
                    "enabled mode requires an explicit 900- or 3600-second "
                    "non-OWA archive hole window"
                )
        elif self.archive_hole_window_seconds not in {0, *valid_archive_windows}:
            raise ValueError("archive hole window must be 0, 900, or 3600 seconds")
        elif self.archive_non_owa_hole_window_seconds not in {
            0, *valid_archive_windows
        }:
            raise ValueError(
                "non-OWA archive hole window must be 0, 900, or 3600 seconds"
            )
        if self.archive_partition_cutover_ms < 0:
            raise ValueError("archive partition cutover cannot be negative")
        if self.archive_partition_cutover_ms:
            if self.archive_partition_cutover_ms % 3_600_000:
                raise ValueError("archive partition cutover must align to a UTC hour")
            if self.archive_post_cutover_window_seconds not in valid_archive_windows:
                raise ValueError(
                    "archive partition cutover requires an explicit 900- or "
                    "3600-second post-cutover window"
                )
        elif self.archive_post_cutover_window_seconds:
            raise ValueError(
                "archive post-cutover window requires a partition cutover"
            )
        if any(
            not isinstance(value, str) or not value.strip()
            for value in self.delete_source_allowlist
        ):
            raise ValueError("cleanup allowlist values must be nonempty strings")
        if (
            "*" in self.delete_source_allowlist
            and len(self.delete_source_allowlist) != 1
        ):
            raise ValueError(
                "the cleanup wildcard '*' must be the only cleanup allowlist value"
            )
        if self.mode is FinalizerMode.ACTIVE:
            if not self.source_allowlist:
                raise ValueError("active mode requires an explicit source allowlist")
            if not self.catalog_required or not self.soh_required:
                raise ValueError("active mode requires canonical catalog and SOH fencing")
            if self.delete_landing_enabled and not self.delete_source_allowlist:
                raise ValueError(
                    "landing deletion requires an explicit source cleanup allowlist"
                )
        elif self.delete_landing_enabled or self.tier_recovery_enabled:
            raise ValueError("shadow/disabled mode cannot delete or tier source data")
        if self.live_demotion_enabled and self.mode is not FinalizerMode.ACTIVE:
            raise ValueError("live demotion is valid only in active mode")

    @classmethod
    def from_env(cls) -> "FinalizerConfig":
        raw_mode = os.environ.get("FINALIZER_MODE", "disabled").strip().lower()
        try:
            mode = FinalizerMode(raw_mode)
        except ValueError as exc:
            raise ValueError("FINALIZER_MODE must be disabled, shadow, or active") from exc
        return cls(
            mode=mode,
            source_allowlist=_allowlist("FINALIZER_SOURCE_ALLOWLIST_JSON"),
            live_window_ms=_integer("FINALIZER_LIVE_WINDOW_MS", 1_800_000),
            max_future_skew_ms=_integer("FINALIZER_MAX_FUTURE_SKEW_MS", 300_000),
            live_demotion_enabled=_bool(
                "FINALIZER_LIVE_DEMOTION_ENABLED", False
            ),
            redis_rate_per_second=_floating(
                "FINALIZER_REDIS_RATE_PER_SECOND", 25.0
            ),
            redis_batch_size=_integer("FINALIZER_REDIS_BATCH_SIZE", 8),
            redis_max_inflight=_integer("FINALIZER_REDIS_MAX_INFLIGHT", 8),
            voice_threshold=_floating("FINALIZER_VOICE_THRESHOLD", 0.5),
            worker_lease_ms=_integer("FINALIZER_SOURCE_LEASE_MS", 180_000),
            archive_hole_window_seconds=_integer(
                "FINALIZER_ARCHIVE_HOLE_WINDOW_SECONDS", 0
            ),
            archive_partition_cutover_ms=_integer(
                "FINALIZER_ARCHIVE_PARTITION_CUTOVER_MS", 0
            ),
            archive_post_cutover_window_seconds=_integer(
                "FINALIZER_ARCHIVE_POST_CUTOVER_WINDOW_SECONDS", 0
            ),
            archive_non_owa_hole_window_seconds=_integer(
                "FINALIZER_ARCHIVE_NON_OWA_HOLE_WINDOW_SECONDS", 0
            ),
            delete_landing_enabled=_bool(
                "FINALIZER_DELETE_LANDING_ENABLED", False
            ),
            delete_source_allowlist=_allowlist(
                "FINALIZER_DELETE_SOURCE_ALLOWLIST_JSON"
            ),
            tier_recovery_enabled=_bool(
                "FINALIZER_TIER_RECOVERY_ENABLED", False
            ),
            catalog_required=_bool("FINALIZER_CATALOG_REQUIRED", True),
            soh_required=_bool("FINALIZER_SOH_REQUIRED", True),
        )

    def source_allowed(
        self, source_id: str, blob_name: str, source_alias: str = ""
    ) -> bool:
        """Prefix/glob-free allowlist matching keeps cutover review obvious."""
        if not self.source_allowlist:
            return False
        return any(
            value and value in self.source_allowlist
            for value in (source_alias, source_id, blob_name)
        )

    def source_cleanup_allowed(self, source_key: str, blob_name: str = "") -> bool:
        """Return whether destructive cleanup was explicitly selected.

        There is no prefix or glob matching.  ``*`` is a conspicuous Terraform
        opt-in used only after the exact-source canary has passed.
        """

        del blob_name  # A mutable name cannot select one immutable generation.
        allowed = self.delete_source_allowlist
        return bool(
            self.delete_landing_enabled
            and (
                "*" in allowed
                or source_key in allowed
            )
        )


@dataclass(frozen=True)
class WorkerConfig:
    queue_visibility_seconds: int = 900
    queue_renew_seconds: int = 60
    max_dequeue: int = 5
    reconcile_enabled: bool = True
    reconcile_interval_seconds: int = 60
    reconcile_list_page_size: int = 100
    reconcile_max_blobs_per_pass: int = 1_000
    reconcile_max_jobs_per_pass: int = 100
    reconcile_claim_ttl_seconds: int = 300
    reconcile_retry_after_seconds: int = 21_600

    def __post_init__(self) -> None:
        if self.queue_visibility_seconds < 120:
            raise ValueError("queue visibility must allow long publication calls")
        if not 0 < self.queue_renew_seconds < self.queue_visibility_seconds / 2:
            raise ValueError("queue renewal must be less than half the visibility")
        if self.max_dequeue < 1:
            raise ValueError("max dequeue must be positive")
        if self.reconcile_interval_seconds < 1:
            raise ValueError("source reconciliation interval must be positive")
        if min(
            self.reconcile_list_page_size,
            self.reconcile_max_blobs_per_pass,
            self.reconcile_max_jobs_per_pass,
        ) < 1:
            raise ValueError("source reconciliation bounds must be positive")
        if self.reconcile_max_jobs_per_pass > self.reconcile_max_blobs_per_pass:
            raise ValueError(
                "source reconciliation job bound cannot exceed its Blob bound"
            )
        if self.reconcile_claim_ttl_seconds < 1:
            raise ValueError("source reconciliation claim TTL must be positive")
        if self.reconcile_retry_after_seconds <= self.reconcile_claim_ttl_seconds:
            raise ValueError(
                "source reconciliation retry must exceed its claim TTL"
            )

    @classmethod
    def from_env(cls) -> "WorkerConfig":
        return cls(
            queue_visibility_seconds=_integer(
                "FINALIZER_QUEUE_VISIBILITY_S", 900
            ),
            queue_renew_seconds=_integer("FINALIZER_QUEUE_RENEW_S", 60),
            max_dequeue=_integer("FINALIZER_MAX_DEQUEUE", 5),
            reconcile_enabled=_bool("FINALIZER_RECONCILE_ENABLED", True),
            reconcile_interval_seconds=_integer(
                "FINALIZER_RECONCILE_INTERVAL_S", 60
            ),
            reconcile_list_page_size=_integer(
                "FINALIZER_RECONCILE_LIST_PAGE_SIZE", 100
            ),
            reconcile_max_blobs_per_pass=_integer(
                "FINALIZER_RECONCILE_MAX_BLOBS_PER_PASS", 1_000
            ),
            reconcile_max_jobs_per_pass=_integer(
                "FINALIZER_RECONCILE_MAX_JOBS_PER_PASS", 100
            ),
            reconcile_claim_ttl_seconds=_integer(
                "FINALIZER_RECONCILE_CLAIM_TTL_S", 300
            ),
            reconcile_retry_after_seconds=_integer(
                "FINALIZER_RECONCILE_RETRY_AFTER_S", 21_600
            ),
        )
