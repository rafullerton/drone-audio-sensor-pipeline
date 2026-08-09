"""One canonical hourly archive publication boundary.

Both durability adapters hand an already policy-filtered :class:`HourBucket`
to this class.  Packaging, schema-v2 Blob commit, SOH embedding, stable catalog
fencing, and token-device enrollment therefore cannot drift between the Redis
stream archiver and the Blob Finalizer.
"""

from __future__ import annotations

import re

from .blobstore import BlobStore, HourCommit
from .catalog import AudioCatalog
from .packager import HourBucket, package
from .soh import attach_soh


class ArchivePublicationError(RuntimeError):
    """The bucket cannot be declared canonically published."""


_CLOCK_HOUR_RE = re.compile(r"^\d{4}/\d{2}/\d{2}/\d{2}$")
_QUARTER_KEY_RE = re.compile(r"^\d{4}/\d{2}/\d{2}/\d{2}-(?:00|15|30|45)00$")


class ArchivePublisher:
    def __init__(
        self,
        cfg,
        blob: BlobStore,
        catalog: AudioCatalog,
        *,
        require_catalog: bool | None = None,
        require_soh: bool | None = None,
        publish_catalog: bool | None = None,
        embed_soh: bool | None = None,
        max_archive_pcm_bytes: int | None = None,
    ) -> None:
        self._cfg = cfg
        self._blob = blob
        self._catalog = catalog
        configured_catalog = bool(cfg.catalog.enabled and cfg.catalog.endpoint)
        self._require_catalog = (
            configured_catalog if require_catalog is None else require_catalog
        )
        self._publish_catalog = (
            configured_catalog if publish_catalog is None else publish_catalog
        )
        self._partition_fence = configured_catalog or self._require_catalog
        self._embed_soh = (
            bool(cfg.catalog.soh_embed_enabled) if embed_soh is None else embed_soh
        )
        self._require_soh = (
            configured_catalog and self._embed_soh
            if require_soh is None else require_soh
        )
        self._max_archive_pcm_bytes = int(
            max_archive_pcm_bytes
            if max_archive_pcm_bytes is not None
            else cfg.batch.max_archive_pcm_bytes
        )
        if self._max_archive_pcm_bytes <= 0:
            raise ArchivePublicationError(
                "decoded archive PCM limit must be positive"
            )
        if self._require_catalog and not self._publish_catalog:
            raise ArchivePublicationError(
                "required catalog publication cannot be disabled"
            )
        if self._require_soh and not self._embed_soh:
            raise ArchivePublicationError(
                "required SOH publication cannot run with SOH embedding disabled"
            )

    def _enrich_soh(
        self,
        manifest: dict,
        *,
        source_first_captured_ms: int | None = None,
        source_last_captured_ms: int | None = None,
    ) -> dict:
        if not self._embed_soh:
            return manifest
        first_values = [
            value for value in (
                manifest.get("first_captured_ms"), source_first_captured_ms
            ) if value is not None
        ]
        last_values = [
            value for value in (
                manifest.get("last_captured_ms"), source_last_captured_ms
            ) if value is not None
        ]
        records = self._catalog.read_soh_window(
            manifest.get("device_id"),
            min(first_values) if first_values else None,
            max(last_values) if last_values else None,
            strict=self._require_soh,
        )
        return attach_soh(manifest, records)

    def manifest_path_for(self, bucket: HourBucket) -> str:
        return self.manifest_path_for_identity(
            origin=bucket.origin,
            device_id=bucket.device_id,
            hour_key=bucket.hour_key,
        )

    def manifest_path_for_identity(
        self, *, origin: str, device_id: str, hour_key: str
    ) -> str:
        """Return the stable manifest identity for a canonical partition."""

        return self._blob.manifest_path_for(origin, device_id, hour_key)

    def read_current_hour(
        self, *, origin: str, device_id: str, hour_key: str
    ) -> tuple[bytes, dict] | None:
        """Read the current manifest pointer and its referenced immutable FLAC."""

        return self._blob.read_hour(
            origin=origin,
            device_id=device_id,
            hour_key=hour_key,
        )

    def is_current_commit(
        self,
        *,
        origin: str,
        device_id: str,
        hour_key: str,
        transaction_id: str,
    ) -> bool:
        """Re-read the stable manifest pointer as an end-of-pass fence."""

        return self._blob.is_current_commit(
            origin=origin,
            device_id=device_id,
            hour_key=hour_key,
            transaction_id=transaction_id,
        )

    def read_catalog_entry(self, device_id: str, catalog_id_path: str) -> dict:
        """Strictly read the current stable ``audio_catalog`` row."""

        item = self._catalog.read_archive_entry(
            device_id,
            catalog_id_path,
            strict=True,
        )
        if item is None:  # Defensive for non-conforming catalog adapters.
            raise ArchivePublicationError(
                f"audio catalog row is missing: {catalog_id_path}"
            )
        return item

    def read_soh_history_record(self, device_id: str, record_id: str) -> dict:
        """Strictly read one exact SoH record from Cosmos history."""

        item = self._catalog.read_soh_history_record(
            device_id,
            record_id,
            strict=True,
        )
        if item is None:  # Defensive for non-conforming catalog adapters.
            raise ArchivePublicationError(
                f"SOH history record is missing: {record_id}"
            )
        return item

    def partition_keys_for_hour(
        self, device_id: str, clock_hour_key: str, *, origin: str
    ) -> tuple[str, ...]:
        """Read authoritative historical layout evidence from ``audio_catalog``."""

        return self._catalog.partition_keys_for_hour(
            device_id, clock_hour_key, origin=origin, strict=True
        )

    @staticmethod
    def _catalog_window(
        *, origin: str, device_id: str, clock_hour_key: str,
        evidence: set[str],
    ) -> int | None:
        allowed = {
            clock_hour_key,
            *(clock_hour_key + suffix for suffix in (
                "-0000", "-1500", "-3000", "-4500"
            )),
        }
        unknown = evidence - allowed
        if unknown:
            raise ArchivePublicationError(
                "audio_catalog returned unsupported archive partition keys for "
                f"{origin}/{device_id}/{clock_hour_key}: {sorted(unknown)}"
            )
        has_hourly = clock_hour_key in evidence
        has_quarters = bool(evidence - {clock_hour_key})
        if has_hourly and has_quarters:
            raise ArchivePublicationError(
                "audio_catalog contains mixed hourly and 15-minute layouts for "
                f"{origin}/{device_id}/{clock_hour_key}"
            )
        return 3600 if has_hourly else 900 if has_quarters else None

    def resolve_partition_window(
        self,
        *,
        origin: str,
        device_id: str,
        clock_hour_key: str,
        proposed_window: int,
    ) -> int:
        """Return the catalog-compatible, immutable clock-hour layout winner."""

        # Local/test publishers without the production catalog fence preserve
        # their configured short windows and never create production markers.
        if not self._partition_fence:
            return proposed_window
        if proposed_window not in {900, 3600}:
            raise ArchivePublicationError(
                f"unsupported proposed archive partition: {proposed_window}s"
            )
        evidence = set(self.partition_keys_for_hour(
            device_id, clock_hour_key, origin=origin
        ))
        existing_window = self._catalog_window(
            origin=origin,
            device_id=device_id,
            clock_hour_key=clock_hour_key,
            evidence=evidence,
        )
        winner = self._blob.claim_partition_layout(
            origin=origin,
            device_id=device_id,
            clock_hour_key=clock_hour_key,
            window_seconds=existing_window or proposed_window,
        )
        if existing_window is not None and winner != existing_window:
            raise ArchivePublicationError(
                "archive partition marker conflicts with audio_catalog: "
                f"{origin}/{device_id}/{clock_hour_key} catalog={existing_window}s "
                f"marker={winner}s"
            )
        return winner

    @staticmethod
    def _partition_shape(hour_key: str) -> tuple[str, int]:
        if _CLOCK_HOUR_RE.fullmatch(hour_key):
            return hour_key, 3600
        if _QUARTER_KEY_RE.fullmatch(hour_key):
            return hour_key[:13], 900
        raise ArchivePublicationError(
            f"unsupported canonical archive key: {hour_key}"
        )

    def _fence_partition_layout(self, bucket: HourBucket) -> None:
        if not self._partition_fence:
            return
        clock_hour_key, requested_window = self._partition_shape(bucket.hour_key)
        winner = self.resolve_partition_window(
            origin=bucket.origin,
            device_id=bucket.device_id,
            clock_hour_key=clock_hour_key,
            proposed_window=requested_window,
        )
        if winner != requested_window:
            raise ArchivePublicationError(
                "bucket archive partition does not match immutable winner: "
                f"{bucket.origin}/{bucket.device_id}/{clock_hour_key} "
                f"bucket={requested_window}s winner={winner}s"
            )

    def publish_hour(self, bucket: HourBucket) -> HourCommit:
        """Publish one non-empty, already voice-filtered canonical hour.

        A successful return proves the schema-v2 manifest/immutable FLAC commit
        and, when configured as required, the fenced Cosmos ``audio_catalog``
        row.  Adapter-specific ACK, outbox deletion, ledger mutation, and source
        cleanup happen only after this call returns.
        """
        if not bucket.bursts:
            raise ArchivePublicationError("cannot publish an empty canonical hour")
        flac, manifest = package(
            bucket, max_pcm_bytes=self._max_archive_pcm_bytes
        )

        # This happens after bounded packaging but before any canonical revision,
        # pending pointer, manifest, or catalog mutation.
        self._fence_partition_layout(bucket)

        def index_committed(commit: HourCommit) -> None:
            if not self._publish_catalog:
                return
            transaction_id = (
                (commit.manifest.get("_archive_commit") or {}).get("transaction_id")
            )

            def still_current() -> bool:
                return bool(transaction_id) and self._blob.is_current_commit(
                    origin=bucket.origin,
                    device_id=bucket.device_id,
                    hour_key=bucket.hour_key,
                    transaction_id=transaction_id,
                )

            indexed = self._catalog.upsert(
                commit.manifest,
                blob_path=commit.blob_path,
                catalog_id_path=commit.catalog_id_path,
                origin=bucket.origin,
                flac_tier=commit.blob_tier,
                size_bytes=len(commit.flac),
                is_current=still_current,
                strict=self._require_catalog,
            )
            if self._require_catalog and not indexed:
                raise ArchivePublicationError(
                    f"catalog did not confirm {commit.catalog_id_path}"
                )

        def enrich_soh(candidate: dict) -> dict:
            return self._enrich_soh(
                candidate,
                source_first_captured_ms=bucket.soh_window_first_captured_ms,
                source_last_captured_ms=bucket.soh_window_last_captured_ms,
            )

        commit = self._blob.commit_hour(
            origin=bucket.origin,
            device_id=bucket.device_id,
            hour_key=bucket.hour_key,
            flac=flac,
            manifest=manifest,
            site=bucket.site,
            enrich=enrich_soh,
            on_committed=index_committed,
            max_pcm_bytes=self._max_archive_pcm_bytes,
        )
        if self._publish_catalog:
            self._catalog.enroll_token_device(
                bucket.device_id, bucket.origin, bucket.site
            )
        return commit
