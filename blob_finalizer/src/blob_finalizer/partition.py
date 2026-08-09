"""Catalog-fenced compatibility routing for historical archive partitions.

The OWA archive changed from one canonical key per UTC hour to four 15-minute
keys.  Backfill must join whichever reader-visible layout already exists; it
must never create a parallel key family merely because the current stream
archiver has a different window setting.  Cosmos ``audio_catalog`` is the
authoritative evidence for existing keys.  Only a period with no catalog
evidence may use the operator-attested hole policy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Protocol

from archiver.batcher import _hour_key

from .models import PacketDescriptor
from .runtime import FinalizerConfig


_SUPPORTED_WINDOWS = frozenset({900, 3600})
_QUARTER_SUFFIXES = ("-0000", "-1500", "-3000", "-4500")


class ArchivePartitionError(RuntimeError):
    """A source cannot be mapped to one unambiguous canonical key family."""


class ArchivePartitionConflict(ArchivePartitionError):
    """The authoritative catalog contains overlapping partition layouts."""


class PartitionCatalog(Protocol):
    def partition_keys_for_hour(
        self, device_id: str, clock_hour_key: str, *, origin: str
    ) -> tuple[str, ...]: ...

    def resolve_partition_window(
        self,
        *,
        origin: str,
        device_id: str,
        clock_hour_key: str,
        proposed_window: int,
    ) -> int: ...


@dataclass(frozen=True)
class SourcePartitionPlan:
    """Retry-stable archive routing for all clock hours touched by a source."""

    window_by_clock_hour: Mapping[tuple[str, str], int]
    expected_hours: frozenset[tuple[str, str]]

    @property
    def identities(self) -> tuple[str, ...]:
        return tuple(sorted(f"{device_id}/{key}" for device_id, key in self.expected_hours))

    def archive_key(self, device_id: str, captured_ms: int) -> str:
        captured_s = captured_ms // 1000
        clock_start_s = (captured_s // 3600) * 3600
        clock_key = _hour_key(clock_start_s, 3600)
        try:
            window_seconds = self.window_by_clock_hour[(device_id, clock_key)]
        except KeyError as exc:  # pragma: no cover - plan/decoder invariant
            raise ArchivePartitionError(
                f"source plan has no partition decision for {device_id}/{clock_key}"
            ) from exc
        bucket_start_s = (captured_s // window_seconds) * window_seconds
        return _hour_key(bucket_start_s, window_seconds)


class ArchivePartitionResolver:
    """Resolve existing layouts from Cosmos and explicit policy for pure holes."""

    def __init__(self, catalog: PartitionCatalog, config: FinalizerConfig) -> None:
        self._catalog = catalog
        self._hole_window = config.archive_hole_window_seconds
        self._cutover_ms = config.archive_partition_cutover_ms
        self._post_cutover_window = config.archive_post_cutover_window_seconds
        self._non_owa_hole_window = (
            config.archive_non_owa_hole_window_seconds
        )

    @staticmethod
    def _clock_hour(captured_ms: int) -> tuple[int, str]:
        captured_s = captured_ms // 1000
        clock_start_s = (captured_s // 3600) * 3600
        return clock_start_s, _hour_key(clock_start_s, 3600)

    def _hole_window_for(self, clock_start_s: int, ring: str) -> int:
        if ring == "owa":
            window = self._hole_window
            if self._cutover_ms and clock_start_s * 1000 >= self._cutover_ms:
                window = self._post_cutover_window
        elif ring in {"quad", "hold"}:
            window = self._non_owa_hole_window
        else:
            raise ArchivePartitionError(
                f"unsupported trusted archive ring for pure hole: {ring!r}"
            )
        if window not in _SUPPORTED_WINDOWS:
            # FinalizerConfig rejects this for enabled workers.  Keep the guard
            # local as well so direct/test construction cannot silently invent a
            # layout for accepted audio.
            raise ArchivePartitionError(
                "pure archive hole has no explicit 900- or 3600-second policy"
            )
        return window

    @staticmethod
    def _catalog_window(
        device_id: str, clock_key: str, evidence: tuple[str, ...]
    ) -> int | None:
        values = set(evidence)
        allowed = {clock_key, *(clock_key + suffix for suffix in _QUARTER_SUFFIXES)}
        unknown = values - allowed
        if unknown:
            raise ArchivePartitionConflict(
                "audio_catalog returned unsupported partition keys for "
                f"{device_id}/{clock_key}: {sorted(unknown)}"
            )
        has_hour = clock_key in values
        quarter_keys = values - {clock_key}
        if has_hour and quarter_keys:
            raise ArchivePartitionConflict(
                "audio_catalog contains both hourly and 15-minute canonical "
                f"keys for {device_id}/{clock_key}: {sorted(values)}"
            )
        if has_hour:
            return 3600
        if quarter_keys:
            return 900
        return None

    def plan(self, descriptor: PacketDescriptor) -> SourcePartitionPlan:
        metadata = descriptor.metadata
        if metadata.captured_ms is None:
            raise ArchivePartitionError("source capture time is required for partitioning")

        touched: set[tuple[str, str]] = set()
        clock_starts: dict[tuple[str, str], int] = {}
        offset = 0
        while offset < descriptor.frames:
            sample_count = min(descriptor.interval_frames, descriptor.frames - offset)
            if sample_count < descriptor.interval_frames // 2:
                break
            captured_ms = metadata.captured_ms + int(
                offset / descriptor.sample_rate * 1000
            )
            clock_start_s, clock_key = self._clock_hour(captured_ms)
            for channel in range(descriptor.channels):
                device_id = metadata.channel_device_id(channel, descriptor.channels)
                identity = (device_id, clock_key)
                touched.add(identity)
                clock_starts[identity] = clock_start_s
            offset += sample_count

        windows: dict[tuple[str, str], int] = {}
        for device_id, clock_key in sorted(touched):
            evidence = tuple(
                self._catalog.partition_keys_for_hour(
                    device_id, clock_key, origin=metadata.origin
                )
            )
            window = self._catalog_window(device_id, clock_key, evidence)
            if window is None:
                window = self._hole_window_for(
                    clock_starts[(device_id, clock_key)], metadata.ring
                )
            window = self._catalog.resolve_partition_window(
                origin=metadata.origin,
                device_id=device_id,
                clock_hour_key=clock_key,
                proposed_window=window,
            )
            if window not in _SUPPORTED_WINDOWS:
                raise ArchivePartitionError(
                    "partition marker returned an unsupported archive window: "
                    f"{window}"
                )
            windows[(device_id, clock_key)] = window

        expected: set[tuple[str, str]] = set()
        offset = 0
        provisional = SourcePartitionPlan(windows, frozenset())
        while offset < descriptor.frames:
            sample_count = min(descriptor.interval_frames, descriptor.frames - offset)
            if sample_count < descriptor.interval_frames // 2:
                break
            captured_ms = metadata.captured_ms + int(
                offset / descriptor.sample_rate * 1000
            )
            for channel in range(descriptor.channels):
                device_id = metadata.channel_device_id(channel, descriptor.channels)
                expected.add((device_id, provisional.archive_key(device_id, captured_ms)))
            offset += sample_count

        return SourcePartitionPlan(windows, frozenset(expected))
