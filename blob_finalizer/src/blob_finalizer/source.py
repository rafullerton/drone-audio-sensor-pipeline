"""Bounded download, validation, metadata normalization, and WAV decoding.

This module deliberately has no dependency on ``gov_receiver.receiver``.  The
receiver module creates Redis clients and reads mandatory environment variables
at import time, which makes it unsuitable as a shared correctness boundary.
"""

from __future__ import annotations

import copy
import hashlib
import json
import stat
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Callable, Iterator, Mapping

import numpy as np
import soundfile as sf
from gov_receiver.source_contract import (
    DEFAULT_GROUP_SITE,
    DEFAULT_GROUP_US,
    DEFAULT_STATION_LOC,
    is_number as _number,
    normalize_soh,
    parse_start_ms,
    resolve_route,
)

from .config import SourceConfig
from .models import (
    ArchiveOnlyReason,
    AudioInterval,
    canonical_etag,
    DownloadedSource,
    Location,
    PacketDescriptor,
    ResolvedMetadata,
    SourceRef,
    TimestampStatus,
)


class SourceError(Exception):
    """Base class for source-boundary failures."""


class SourceChangedError(SourceError):
    """The downloaded generation did not match the queued immutable source."""


class SourceTooLargeError(SourceError):
    """The compressed source exceeded its configured byte limit."""


class UnsafeArchiveError(SourceError):
    """The ZIP structure is malformed, ambiguous, or exceeds safety limits."""


class InvalidAudioError(SourceError):
    """The selected WAV cannot be decoded under the packet contract."""


def _property(value: Any, name: str, default: Any = "") -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _if_not_modified() -> Any:
    # Azure is intentionally a lazy dependency so pure decoder tests need only
    # NumPy/libsndfile.  Production images include azure-core.
    try:
        from azure.core import MatchConditions

        return MatchConditions.IfNotModified
    except ImportError:  # pragma: no cover - production has azure-core
        return "IfNotModified"


def stream_download(
    container_client: Any,
    ref: SourceRef,
    config: SourceConfig | None = None,
) -> DownloadedSource:
    """Conditionally stream one Azure generation into a seekable spool.

    ``StorageStreamDownloader.readall`` is never used.  The source SHA-256 is
    computed in the same pass as the bounded write.  The returned file remains
    owned by the caller and should be closed (or used as a context manager).
    """

    config = config or SourceConfig()
    kwargs: dict[str, Any] = {"max_concurrency": 1}
    if ref.etag:
        kwargs.update(etag=ref.etag, match_condition=_if_not_modified())
    if ref.version_id:
        kwargs["version_id"] = ref.version_id

    spool = tempfile.SpooledTemporaryFile(
        max_size=config.spool_memory_bytes, mode="w+b"
    )
    digest = hashlib.sha256()
    size = 0
    try:
        downloader = container_client.download_blob(ref.name, **kwargs)
        properties = getattr(downloader, "properties", None)
        declared_size = _property(properties, "size", None)
        if declared_size is not None and int(declared_size) > config.max_source_bytes:
            raise SourceTooLargeError(
                f"source declares {declared_size} bytes; limit is "
                f"{config.max_source_bytes}"
            )
        chunks = getattr(downloader, "chunks", None)
        if not callable(chunks):
            raise SourceError("Azure downloader does not expose bounded chunks()")
        for chunk in chunks():
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise SourceError("Azure downloader yielded a non-bytes chunk")
            chunk_size = len(chunk)
            if chunk_size > config.download_chunk_bytes:
                raise SourceError(
                    f"Azure downloader chunk {chunk_size} exceeds configured bound "
                    f"{config.download_chunk_bytes}"
                )
            size += chunk_size
            if size > config.max_source_bytes:
                raise SourceTooLargeError(
                    f"source exceeds {config.max_source_bytes} bytes"
                )
            digest.update(chunk)
            spool.write(chunk)

        got_etag = str(_property(properties, "etag", ref.etag) or ref.etag)
        got_version = str(
            _property(properties, "version_id", ref.version_id) or ref.version_id
        )
        if (
            ref.etag
            and got_etag
            and canonical_etag(got_etag) != canonical_etag(ref.etag)
        ):
            raise SourceChangedError(
                f"source ETag changed from {ref.etag!r} to {got_etag!r}"
            )
        if ref.version_id and got_version and got_version != ref.version_id:
            raise SourceChangedError(
                f"source version changed from {ref.version_id!r} to {got_version!r}"
            )

        resolved = SourceRef(
            account=ref.account,
            container=ref.container,
            name=ref.name,
            etag=got_etag,
            version_id=got_version,
            uploaded_ms=ref.uploaded_ms,
        )
        spool.seek(0)
        return DownloadedSource(
            ref=resolved,
            sha256=digest.hexdigest(),
            size_bytes=size,
            file=spool,
        )
    except Exception:
        spool.close()
        raise


def _timestamp(
    metadata: Mapping[str, Any], now_ms: int, max_future_skew_ms: int
) -> tuple[int | None, TimestampStatus]:
    raw_captured = metadata.get("captured_ms")
    if raw_captured is not None:
        if not _number(raw_captured):
            return None, TimestampStatus.MALFORMED
        captured_ms = int(raw_captured)
    else:
        raw_start = metadata.get("start_time")
        captured_ms = parse_start_ms(raw_start)
        if captured_ms is None:
            status = (
                TimestampStatus.MISSING
                if raw_start is None or raw_start == ""
                else TimestampStatus.MALFORMED
            )
            return None, status

    # The archive layout cannot represent dates outside Python's UTC datetime
    # range.  Epoch zero remains a valid (very old) archive-only timestamp.
    if captured_ms < 0 or _hour_key(captured_ms) is None:
        return captured_ms, TimestampStatus.OUT_OF_RANGE
    if captured_ms > now_ms + max_future_skew_ms:
        return captured_ms, TimestampStatus.FUTURE
    return captured_ms, TimestampStatus.VALID


def _normalized_soh(
    metadata: Mapping[str, Any], captured_ms: int | None, location: Location
) -> Mapping[str, Any] | None:
    return normalize_soh(
        metadata,
        captured_ms=captured_ms,
        latitude=location.latitude,
        longitude=location.longitude,
        altitude=location.altitude,
    )


class GovMetadataResolver:
    """Injectable, side-effect-free resolver for current gov packet metadata."""

    def __init__(
        self,
        locate: Callable[[float | int, float | int], Mapping[str, Any]] | None = None,
        *,
        quad_stream: str = "audio_bursts",
        owa_stream: str = "audio_bursts_owa",
        hold_stream: str = "audio_bursts_hold",
        null_island_site: str = "Null Island",
        group_site: Mapping[str, str] | None = None,
        group_us: Mapping[str, bool] | None = None,
        station_locations: Mapping[str, tuple[float, float, str]] | None = None,
        max_future_skew_ms: int = 5 * 60 * 1000,
    ):
        self.locate = locate
        self.quad_stream = quad_stream
        self.owa_stream = owa_stream
        self.hold_stream = hold_stream
        self.null_island_site = null_island_site
        self.group_site = dict(DEFAULT_GROUP_SITE if group_site is None else group_site)
        self.group_us = dict(DEFAULT_GROUP_US if group_us is None else group_us)
        self.station_locations = dict(
            DEFAULT_STATION_LOC if station_locations is None else station_locations
        )
        self.max_future_skew_ms = max_future_skew_ms

    def __call__(
        self, metadata: Mapping[str, Any], *, now_ms: int
    ) -> ResolvedMetadata:
        if not isinstance(metadata, Mapping):
            raise UnsafeArchiveError("metadata JSON must contain an object")
        route = resolve_route(
            metadata,
            locate=self._locate,
            quad_stream=self.quad_stream,
            owa_stream=self.owa_stream,
            hold_stream=self.hold_stream,
            null_island_site=self.null_island_site,
            group_site=self.group_site,
            group_us=self.group_us,
            station_locations=self.station_locations,
        )
        captured_ms, timestamp_status = _timestamp(
            metadata, now_ms, self.max_future_skew_ms
        )
        location = Location(route.latitude, route.longitude, route.altitude)
        return ResolvedMetadata(
            device_id=route.device_id,
            site=route.site,
            stream=route.stream,
            ring=route.ring,
            location=location,
            captured_ms=captured_ms,
            timestamp_status=timestamp_status,
            normalized_soh=_normalized_soh(metadata, captured_ms, location),
            raw_metadata=copy.deepcopy(dict(metadata)),
        )

    def _locate(self, latitude: float | int, longitude: float | int) -> Mapping[str, Any]:
        if self.locate is None:
            return {"site": "Unknown", "us": None}
        located = self.locate(latitude, longitude)
        if not isinstance(located, Mapping):
            raise ValueError("location resolver must return a mapping")
        return located


def _safe_member_name(name: str) -> bool:
    if not name or "\\" in name:
        return False
    path = PurePosixPath(name)
    return not path.is_absolute() and ".." not in path.parts and "" not in path.parts


def _validate_members(
    archive: zipfile.ZipFile, config: SourceConfig
) -> tuple[zipfile.ZipInfo, zipfile.ZipInfo]:
    members = archive.infolist()
    if len(members) > config.max_zip_members:
        raise UnsafeArchiveError(
            f"ZIP has {len(members)} members; limit is {config.max_zip_members}"
        )
    if len(members) != 2:
        raise UnsafeArchiveError("ZIP must contain exactly one JSON and one WAV")

    expanded_bytes = 0
    for member in members:
        if member.is_dir() or not _safe_member_name(member.filename):
            raise UnsafeArchiveError(f"unsafe ZIP member {member.filename!r}")
        mode = (member.external_attr >> 16) & 0xFFFF
        if member.create_system == 3 and stat.S_ISLNK(mode):
            raise UnsafeArchiveError(f"ZIP symlink is not allowed: {member.filename!r}")
        if member.flag_bits & 0x1:
            raise UnsafeArchiveError("encrypted ZIP members are not supported")
        expanded_bytes += member.file_size
        if expanded_bytes > config.max_expanded_bytes:
            raise UnsafeArchiveError(
                f"expanded ZIP exceeds {config.max_expanded_bytes} bytes"
            )
        if member.file_size:
            if member.compress_size <= 0:
                raise UnsafeArchiveError("non-empty ZIP member has zero compressed size")
            ratio = member.file_size / member.compress_size
            if ratio > config.max_compression_ratio:
                raise UnsafeArchiveError(
                    f"ZIP member {member.filename!r} compression ratio "
                    f"{ratio:.1f} exceeds {config.max_compression_ratio:.1f}"
                )

    json_members = [m for m in members if m.filename.lower().endswith(".json")]
    wav_members = [m for m in members if m.filename.lower().endswith(".wav")]
    if len(json_members) != 1 or len(wav_members) != 1:
        raise UnsafeArchiveError("ZIP must contain exactly one JSON and one WAV")
    if json_members[0].file_size > config.max_metadata_bytes:
        raise UnsafeArchiveError(
            f"metadata exceeds {config.max_metadata_bytes} bytes"
        )
    return json_members[0], wav_members[0]


def _preflight_member_count(file: Any, config: SourceConfig) -> None:
    """Reject an oversized central directory before ZipFile allocates entries.

    ``ZipFile`` builds every ``ZipInfo`` during construction, so checking
    ``infolist()`` afterwards is too late for a malicious archive containing
    millions of tiny central-directory records.  ``_EndRecData`` reads only the
    bounded ZIP trailer and includes ZIP64 counts.  Python exposes no public
    equivalent; failure still falls through to ZipFile's full validation.
    """

    try:
        file.seek(0)
        end_record = zipfile._EndRecData(file)  # type: ignore[attr-defined]
        if end_record is not None:
            member_count = int(end_record[zipfile._ECD_ENTRIES_TOTAL])  # type: ignore[attr-defined]
            if member_count > config.max_zip_members:
                raise UnsafeArchiveError(
                    f"ZIP has {member_count} members; limit is "
                    f"{config.max_zip_members}"
                )
    finally:
        file.seek(0)


def _read_metadata(
    archive: zipfile.ZipFile, member: zipfile.ZipInfo, config: SourceConfig
) -> Mapping[str, Any]:
    try:
        with archive.open(member, "r") as stream:
            payload = stream.read(config.max_metadata_bytes + 1)
        if len(payload) > config.max_metadata_bytes:
            raise UnsafeArchiveError(
                f"metadata exceeds {config.max_metadata_bytes} bytes"
            )
        parsed = json.loads(payload.decode("utf-8"))
    except UnsafeArchiveError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, RuntimeError, zipfile.BadZipFile) as exc:
        raise UnsafeArchiveError("metadata JSON is invalid") from exc
    if not isinstance(parsed, Mapping):
        raise UnsafeArchiveError("metadata JSON must contain an object")
    return parsed


def _hour_key(captured_ms: int) -> str | None:
    try:
        return datetime.fromtimestamp(captured_ms / 1000, tz=timezone.utc).strftime(
            "%Y/%m/%d/%H"
        )
    except (OverflowError, OSError, ValueError):
        return None


def _hash_parts(*parts: Any) -> str:
    material = json.dumps(
        list(parts), separators=(",", ":"), ensure_ascii=False
    ).encode()
    return hashlib.sha256(material).hexdigest()


def deterministic_event_id(
    source_id: str, source_channel: int, source_offset_samples: int
) -> str:
    """Retry-stable ID for one physical interval in an immutable source."""

    return _hash_parts(
        "blob-event-v1", source_id, source_channel, source_offset_samples
    )


def _interval_key(
    logical_device_id: str,
    source_id: str,
    source_channel: int,
    source_offset_samples: int,
    captured_ms: int | None,
    sample_rate: int,
    sample_count: int,
) -> str:
    if captured_ms is None:
        # Missing capture time cannot safely merge with a time-addressed archive,
        # but it still needs stable identity for quarantine/ledger reconciliation.
        return _hash_parts(
            "invalid-time-interval-v1",
            source_id,
            logical_device_id,
            source_channel,
            source_offset_samples,
            sample_rate,
            sample_count,
        )
    material = (
        f"{logical_device_id}/{source_channel}/{captured_ms}/"
        f"{sample_rate}/{sample_count}"
    )
    return hashlib.sha256(material.encode()).hexdigest()


class DecodedPacket:
    """Context-managed view over a validated ZIP and block-read WAV."""

    def __init__(
        self,
        source: DownloadedSource,
        resolver: Callable[..., ResolvedMetadata],
        config: SourceConfig,
        now_ms: int,
    ):
        self.source = source
        self.config = config
        self.now_ms = now_ms
        self._archive: zipfile.ZipFile | None = None
        self._wav_member: Any = None
        self._wav: sf.SoundFile | None = None
        self._iterated = False

        try:
            _preflight_member_count(source.file, config)
            self._archive = zipfile.ZipFile(source.file, "r")
            metadata_info, wav_info = _validate_members(self._archive, config)
            raw_metadata = _read_metadata(self._archive, metadata_info, config)
            metadata = resolver(raw_metadata, now_ms=now_ms)
            if not isinstance(metadata, ResolvedMetadata):
                raise TypeError("metadata resolver must return ResolvedMetadata")
            self._wav_member = self._archive.open(wav_info, "r")
            self._wav = sf.SoundFile(self._wav_member)
            wav_rate = int(self._wav.samplerate)
            channels = int(self._wav.channels)
            frames = int(self._wav.frames)
            if wav_rate <= 0 or channels <= 0 or frames < 0:
                raise InvalidAudioError("WAV has invalid rate, channel, or frame metadata")
            if wav_rate > config.max_sample_rate_hz:
                raise InvalidAudioError(
                    f"WAV sample rate {wav_rate} exceeds "
                    f"{config.max_sample_rate_hz} Hz"
                )
            if channels > config.max_channels:
                raise InvalidAudioError(
                    f"WAV channel count {channels} exceeds {config.max_channels}"
                )
            sample_rate = self._sample_rate(raw_metadata, wav_rate)
            if sample_rate != wav_rate:
                raise InvalidAudioError(
                    "metadata sample_rate must match the WAV sample rate"
                )
            interval_frames = int(sample_rate * config.burst_seconds)
            if interval_frames <= 0:
                raise InvalidAudioError("burst duration produces an empty audio interval")
            interval_pcm_bytes = interval_frames * channels * 2
            if interval_pcm_bytes > config.max_interval_pcm_bytes:
                raise InvalidAudioError(
                    f"decoded interval requires {interval_pcm_bytes} PCM bytes; "
                    f"limit is {config.max_interval_pcm_bytes}"
                )
            per_channel = frames // interval_frames
            remainder = frames % interval_frames
            if remainder and remainder >= interval_frames // 2:
                per_channel += 1
            self.descriptor = PacketDescriptor(
                source=source.ref,
                source_sha256=source.sha256,
                source_size_bytes=source.size_bytes,
                metadata=metadata,
                sample_rate=sample_rate,
                wav_sample_rate=wav_rate,
                channels=channels,
                frames=frames,
                interval_frames=interval_frames,
                expected_intervals=per_channel * channels,
                metadata_member=metadata_info.filename,
                wav_member=wav_info.filename,
            )
        except Exception:
            self.close()
            raise

    @staticmethod
    def _sample_rate(metadata: Mapping[str, Any], wav_rate: int) -> int:
        raw_rate = metadata.get("sample_rate")
        if raw_rate in (None, ""):
            return wav_rate
        if isinstance(raw_rate, bool):
            raise InvalidAudioError("sample_rate must be a positive integer")
        try:
            sample_rate = int(raw_rate)
        except (TypeError, ValueError) as exc:
            raise InvalidAudioError("sample_rate must be a positive integer") from exc
        if sample_rate <= 0:
            raise InvalidAudioError("sample_rate must be positive")
        return sample_rate

    def iter_intervals(self) -> Iterator[AudioInterval]:
        """Yield time-major, per-channel five-second PCM16 intervals once."""

        if self._iterated:
            raise RuntimeError("DecodedPacket intervals may only be consumed once")
        self._iterated = True
        wav = self._wav
        if wav is None:
            raise RuntimeError("DecodedPacket is closed")
        descriptor = self.descriptor
        metadata = descriptor.metadata
        offset = 0
        sequence = 0
        while offset < descriptor.frames:
            block = wav.read(
                frames=descriptor.interval_frames,
                dtype="int16",
                always_2d=True,
            )
            sample_count = int(block.shape[0])
            if sample_count == 0:
                break
            if sample_count < descriptor.interval_frames // 2:
                break

            captured_ms = (
                None
                if metadata.captured_ms is None
                else metadata.captured_ms
                + int(offset / descriptor.sample_rate * 1000)
            )
            timestamp_status = metadata.timestamp_status
            hour_key = _hour_key(captured_ms) if captured_ms is not None else None
            if timestamp_status is TimestampStatus.VALID:
                if hour_key is None:
                    timestamp_status = TimestampStatus.OUT_OF_RANGE
                elif captured_ms > self.now_ms + self.config.max_future_skew_ms:
                    timestamp_status = TimestampStatus.FUTURE
            timestamp_valid = timestamp_status is TimestampStatus.VALID
            eligible_until_ms = (
                captured_ms + self.config.live_window_ms
                if timestamp_valid and captured_ms is not None
                else None
            )
            archive_reason = (
                None if timestamp_valid else ArchiveOnlyReason.INVALID_TIME
            )

            for channel in range(descriptor.channels):
                pcm = np.ascontiguousarray(block[:, channel], dtype="<i2")
                pcm.setflags(write=False)
                pcm_digest = hashlib.sha256(pcm.tobytes(order="C")).hexdigest()
                interval_key = _interval_key(
                    metadata.device_id,
                    descriptor.source.source_id,
                    channel,
                    offset,
                    captured_ms,
                    descriptor.sample_rate,
                    sample_count,
                )
                burst_id = hashlib.sha256(
                    f"{interval_key}|{pcm_digest}".encode()
                ).hexdigest()
                yield AudioInterval(
                    source=descriptor.source,
                    source_sha256=descriptor.source_sha256,
                    source_channel=channel,
                    source_offset_samples=offset,
                    seq=sequence,
                    logical_device_id=metadata.device_id,
                    device_id=metadata.channel_device_id(channel, descriptor.channels),
                    captured_ms=captured_ms,
                    timestamp_status=timestamp_status,
                    eligible_until_ms=eligible_until_ms,
                    archive_only_reason=archive_reason,
                    hour_key=hour_key,
                    sample_rate=descriptor.sample_rate,
                    sample_count=sample_count,
                    duration_ms=int(sample_count / descriptor.sample_rate * 1000),
                    site=metadata.site,
                    stream=metadata.stream,
                    ring=metadata.ring,
                    origin=metadata.origin,
                    event_id=deterministic_event_id(
                        descriptor.source.source_id, channel, offset
                    ),
                    interval_key=interval_key,
                    pcm_sha256=pcm_digest,
                    burst_id=burst_id,
                    pcm=pcm,
                )
            sequence += 1
            offset += sample_count

    def close(self) -> None:
        if self._wav is not None:
            self._wav.close()
            self._wav = None
        if self._wav_member is not None:
            self._wav_member.close()
            self._wav_member = None
        if self._archive is not None:
            self._archive.close()
            self._archive = None

    def __enter__(self) -> "DecodedPacket":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:  # noqa: ANN001
        self.close()


def open_packet(
    source: DownloadedSource,
    resolver: Callable[..., ResolvedMetadata],
    config: SourceConfig | None = None,
    *,
    now_ms: int | None = None,
) -> DecodedPacket:
    """Validate and open a source for bounded interval iteration."""

    config = config or SourceConfig()
    return DecodedPacket(
        source,
        resolver,
        config,
        int(time.time() * 1000) if now_ms is None else int(now_ms),
    )
