"""Compact durable archive segments into one canonical window object.

WHY THIS EXISTS
The finalizer publishes one archive window per landing ZIP, and each gov ZIP is
a single ~4-5s burst. ``blobstore.commit_hour`` is a read-modify-write under a
per-window blob lease, so a window holding N bursts is built by N successive
full rewrites -- amplification of ~N/2. Measured in production: 90.9x at 900s
windows (180 objects, 89.5 MB stored for 0.98 MB of audio) and 290-301x at
3600s. All N bursts also contend for the same lease, which is why raising worker
concurrency produced a LeaseAlreadyPresent storm instead of throughput.

Writing each burst as a durable segment and compacting once per window replaces
that with a single merge. The bytes are written twice -- once as a segment, once
compacted -- so ~2x, which is the floor for any design keeping a canonical
per-window object.

The segment store is the archiver's existing pre-ACK outbox
(``write_outbox`` / ``recover_outbox`` / ``delete_outbox``), live on both
archivers since 2026-08-08. This module supplies only the missing piece: group
recovered segments by window and commit each one.

SAFETY PROPERTIES
- **Compact then delete, never the reverse.** A crash mid-compaction leaves the
  segments intact and the next pass repeats the work harmlessly.
- **Idempotent.** ``publish_hour`` merges rather than replaces, so re-compacting
  a window that already has a canonical object adds nothing and loses nothing.
  This is what makes late arrivals safe: a segment landing after a compaction is
  merged by the next pass.
- **Grace before compacting.** A window boundary is not the end of arrivals --
  SH010 and EJ0B8 hours kept filling for hours past their nominal close -- so a
  window is only eligible once ``window_end + grace`` has passed.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator

from archiver.packager import Burst, HourBucket

log = logging.getLogger(__name__)


def window_start_s(captured_ms: int, window_seconds: int) -> int:
    """Epoch second at which this capture time's window opens."""
    if window_seconds <= 0:
        raise ValueError("window_seconds must be positive")
    return (int(captured_ms) // 1000 // window_seconds) * window_seconds


def window_key(captured_ms: int, window_seconds: int) -> str:
    """Canonical archive key: ``Y/m/d/H`` hourly, ``Y/m/d/H-MMSS`` sub-hour.

    Mirrors ``archiver.batcher._hour_key`` so compacted objects land on exactly
    the same paths the per-burst path would have produced.
    """
    start = window_start_s(captured_ms, window_seconds)
    dt = datetime.fromtimestamp(start, tz=timezone.utc)
    key = dt.strftime("%Y/%m/%d/%H")
    if window_seconds < 3600:
        key += dt.strftime("-%M%S")
    return key


@dataclass
class CompactionResult:
    origin: str
    device_id: str
    hour_key: str
    segments: int
    published: bool
    deleted: bool
    error: str = ""


@dataclass
class _Group:
    origin: str
    device_id: str
    hour_key: str
    sample_rate: int
    site: str
    bursts: list[Burst] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    newest_captured_ms: int = 0


class SegmentCompactor:
    """Group durable segments by archive window and commit each one once.

    ``blobstore`` must provide ``recover_outbox(modified_before=...)`` and
    ``delete_outbox(names)``; ``publisher`` must provide ``publish_hour(bucket)``.
    Both are satisfied by the production archiver objects, so this composes with
    the real path rather than shadowing it.
    """

    def __init__(
        self,
        blobstore: Any,
        publisher: Any,
        *,
        window_seconds: int,
        grace_seconds: int = 300,
        max_windows_per_pass: int = 64,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        if grace_seconds < 0:
            raise ValueError("grace_seconds cannot be negative")
        self._blob = blobstore
        self._publisher = publisher
        self._window = int(window_seconds)
        self._grace = int(grace_seconds)
        self._max_windows = int(max_windows_per_pass)
        self._clock = clock

    # -- grouping ---------------------------------------------------------

    def _group(self, records: Iterable[dict]) -> dict[tuple[str, str, str], _Group]:
        groups: dict[tuple[str, str, str], _Group] = {}
        for rec in records:
            captured = int(rec.get("captured_ms") or 0)
            device = str(rec.get("device_id") or "")
            if not captured or not device:
                # Un-attributable audio must not be silently dropped OR blindly
                # published into someone else's window; leave the segment for a
                # human. It stays durable either way.
                log.warning("skipping unattributable segment %s", rec.get("name"))
                continue
            key = window_key(captured, self._window)
            gk = (str(rec.get("origin") or "prod"), device, key)
            g = groups.get(gk)
            if g is None:
                g = _Group(
                    origin=gk[0], device_id=device, hour_key=key,
                    sample_rate=int(rec.get("sample_rate") or 0),
                    site=str(rec.get("site") or ""),
                )
                groups[gk] = g
            g.bursts.append(Burst(
                device_id=device,
                origin=g.origin,
                seq=int(rec.get("seq") or 0),
                captured_ms=captured,
                sample_rate=int(rec.get("sample_rate") or g.sample_rate),
                site=str(rec.get("site") or g.site),
                flac=rec["flac"],
                codec=str(rec.get("codec") or "flac"),
                bypass_voice=bool(rec.get("bypass_voice")),
                src_stream=str(rec.get("src_stream") or ""),
            ))
            g.names.append(str(rec["name"]))
            g.newest_captured_ms = max(g.newest_captured_ms, captured)
        return groups

    def _is_due(self, group: _Group, now_s: float) -> bool:
        """A window is compactable once its end plus the grace period has passed."""
        end = window_start_s(group.newest_captured_ms, self._window) + self._window
        return now_s >= end + self._grace

    # -- pass -------------------------------------------------------------

    def compact_due(self, now_s: float | None = None) -> list[CompactionResult]:
        now = self._clock() if now_s is None else now_s
        # Never read segments written in the last grace period: they may still
        # be in flight, and recover_outbox skips them without downloading.
        cutoff = datetime.fromtimestamp(now - self._grace, tz=timezone.utc)
        groups = self._group(self._blob.recover_outbox(modified_before=cutoff))

        results: list[CompactionResult] = []
        for gk in sorted(groups):
            if len(results) >= self._max_windows:
                log.info("compaction pass capped at %d windows; %d groups remain",
                         self._max_windows, len(groups) - len(results))
                break
            group = groups[gk]
            if not self._is_due(group, now):
                continue
            results.append(self._compact_one(group))
        return results

    def _compact_one(self, group: _Group) -> CompactionResult:
        result = CompactionResult(
            origin=group.origin, device_id=group.device_id,
            hour_key=group.hour_key, segments=len(group.bursts),
            published=False, deleted=False,
        )
        if not group.bursts:
            return result
        bucket = HourBucket(
            device_id=group.device_id,
            origin=group.origin,
            hour_key=group.hour_key,
            opened_monotonic=time.monotonic(),
            sample_rate=group.sample_rate,
            site=group.site,
            bypass_voice=True,          # blob path is already voice-resolved
            src_stream="blob-finalizer",
        )
        for burst in sorted(group.bursts, key=lambda b: (b.captured_ms, b.seq)):
            bucket.add(burst)
        try:
            self._publisher.publish_hour(bucket)
            result.published = True
        except Exception as exc:  # noqa: BLE001 - one bad window must not stop the pass
            result.error = f"{type(exc).__name__}: {exc}"
            log.exception("compaction publish failed for %s/%s",
                          group.device_id, group.hour_key)
            return result           # segments deliberately retained
        try:
            self._blob.delete_outbox(group.names)
            result.deleted = True
        except Exception as exc:  # noqa: BLE001
            # The audio is committed; orphan segments are wasteful but harmless
            # and the next pass will re-publish (a no-op merge) and retry.
            result.error = f"delete failed: {type(exc).__name__}: {exc}"
            log.exception("segment delete failed for %s/%s",
                          group.device_id, group.hour_key)
        return result
