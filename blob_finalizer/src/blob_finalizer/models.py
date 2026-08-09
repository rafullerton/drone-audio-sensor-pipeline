"""Shared value objects for the Blob Finalizer source boundary.

Reader-facing archive schemas intentionally do not appear here.  These models
carry operational provenance and progress inputs for the ledger, archive
publisher, and bounded Redis admission controller.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, BinaryIO, Mapping


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def canonical_etag(value: str) -> str:
    """Normalize Azure's quoted/weak ETag renderings for durable identity.

    The original value remains on ``SourceRef.etag`` for conditional Blob SDK
    operations. Only ledger/event identity removes representation-only quoting
    so Event Grid and version-aware listing converge on the same generation.
    """

    normalized = str(value or "").strip()
    if normalized[:2].lower() == "w/":
        normalized = normalized[2:].lstrip()
    if (
        len(normalized) >= 2
        and normalized[0] in {'"', "'"}
        and normalized[-1] == normalized[0]
    ):
        normalized = normalized[1:-1]
    return normalized


class TimestampStatus(str, Enum):
    VALID = "valid"
    MISSING = "invalid_missing"
    MALFORMED = "invalid_malformed"
    FUTURE = "invalid_future"
    OUT_OF_RANGE = "invalid_range"


class ArchiveOnlyReason(str, Enum):
    INVALID_TIME = "archive_only_invalid_time"
    AGE = "archive_only_age"
    EXPIRED_WHILE_WAITING = "expired_while_waiting"


class SourceState(str, Enum):
    RECEIVED = "received"
    DECODING = "decoding"
    ARCHIVE_PARTIAL = "archive_partial"
    ARCHIVE_COMMITTED = "archive_committed"
    RECENT_DETECTION_PENDING = "recent_detection_pending"
    COMPLETE = "complete"
    RAW_ARCHIVED = "raw_archived"
    RAW_DELETED = "raw_deleted"
    QUARANTINED = "quarantined"


@dataclass(frozen=True)
class SourceRef:
    """Immutable identity of one Azure Blob generation.

    A mutable blob name alone is never a source identity.  At least one Azure
    generation fence (version ID or ETag) is therefore mandatory.  The content
    SHA-256 is intentionally *not* part of this object; it is computed while
    downloading and carried separately by :class:`DownloadedSource`.
    """

    account: str
    container: str
    name: str
    etag: str = ""
    version_id: str = ""
    uploaded_ms: int = 0

    def __post_init__(self) -> None:
        for field_name in ("account", "container", "name"):
            if not str(getattr(self, field_name)).strip():
                raise ValueError(f"source {field_name} is required")
        for field_name in ("etag", "version_id"):
            if not isinstance(getattr(self, field_name), str):
                raise ValueError(f"source {field_name} must be a string")
        if not (canonical_etag(self.etag) or str(self.version_id).strip()):
            raise ValueError("source ETag or version ID is required")
        if self.uploaded_ms < 0:
            raise ValueError("uploaded_ms cannot be negative")

    @property
    def generation(self) -> str:
        # BlobCreated events commonly omit versionId while version-aware scans
        # return both fields. ETag is present in both and therefore owns the
        # canonical ledger/event identity; versionId remains the exact download
        # address and is the fallback only when an ETag truly is unavailable.
        return canonical_etag(self.etag) or self.version_id.strip()

    @property
    def source_id(self) -> str:
        """Trusted Redis/ledger identity: account/container/name@generation."""

        return f"{self.account}/{self.container}/{self.name}@{self.generation}"


@dataclass
class DownloadedSource:
    """A checksummed, seekable local spool for one immutable source."""

    ref: SourceRef
    sha256: str
    size_bytes: int
    file: BinaryIO = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        self.sha256 = self.sha256.lower()
        if not _SHA256_RE.fullmatch(self.sha256):
            raise ValueError("source sha256 must be a lower-case SHA-256 digest")
        if self.size_bytes < 0:
            raise ValueError("source size cannot be negative")

    @property
    def source_id(self) -> str:
        return self.ref.source_id

    def close(self) -> None:
        self.file.close()

    def __enter__(self) -> "DownloadedSource":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001
        self.close()


@dataclass(frozen=True)
class Location:
    latitude: float | int | None = None
    longitude: float | int | None = None
    altitude: float | int | None = None

    @property
    def has_fix(self) -> bool:
        return (
            isinstance(self.latitude, (int, float))
            and not isinstance(self.latitude, bool)
            and isinstance(self.longitude, (int, float))
            and not isinstance(self.longitude, bool)
            and not (self.latitude == 0 and self.longitude == 0)
        )


@dataclass(frozen=True)
class ResolvedMetadata:
    """Pure normalization of the current government packet contract."""

    device_id: str
    site: str
    stream: str
    ring: str
    location: Location
    captured_ms: int | None
    timestamp_status: TimestampStatus
    normalized_soh: Mapping[str, Any] | None
    raw_metadata: Mapping[str, Any] = field(repr=False, compare=False)
    origin: str = "gov"
    transport: str = "gov-blob-finalizer"

    @property
    def timestamp_valid(self) -> bool:
        return self.timestamp_status is TimestampStatus.VALID

    def channel_device_id(self, channel: int, channel_count: int) -> str:
        if channel < 0 or channel >= channel_count:
            raise IndexError("source channel is outside the WAV channel count")
        return self.device_id if channel_count == 1 else f"{self.device_id}_{channel + 1}"


@dataclass(frozen=True)
class PacketDescriptor:
    """Bounded-decode plan persisted by a source ledger before publication."""

    source: SourceRef
    source_sha256: str
    source_size_bytes: int
    metadata: ResolvedMetadata
    sample_rate: int
    wav_sample_rate: int
    channels: int
    frames: int
    interval_frames: int
    expected_intervals: int
    metadata_member: str
    wav_member: str


@dataclass(frozen=True)
class AudioInterval:
    """One bounded, per-channel PCM interval.

    ``event_id`` is the retry-stable detector-delivery identity derived solely
    from immutable source identity, physical channel, and source offset.
    ``burst_id`` remains the semantic audio identity consumed by the archive
    packager.  Keeping both prevents detector retry identity from changing when
    archive overlap deduplication compares equivalent PCM from another ZIP.
    """

    source: SourceRef
    source_sha256: str
    source_channel: int
    source_offset_samples: int
    seq: int
    logical_device_id: str
    device_id: str
    captured_ms: int | None
    timestamp_status: TimestampStatus
    eligible_until_ms: int | None
    archive_only_reason: ArchiveOnlyReason | None
    hour_key: str | None
    sample_rate: int
    sample_count: int
    duration_ms: int
    site: str
    stream: str
    ring: str
    origin: str
    event_id: str
    interval_key: str
    pcm_sha256: str
    burst_id: str
    pcm: Any = field(repr=False, compare=False)
    archive_mode: str = "blob_source"

    @property
    def source_id(self) -> str:
        return self.source.source_id

    @property
    def timestamp_valid(self) -> bool:
        return self.timestamp_status is TimestampStatus.VALID

    @property
    def archive_only(self) -> bool:
        return self.archive_only_reason is not None
