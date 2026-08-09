"""Hour-bucketing of bursts per device.

Each burst is assigned to a fixed window (default one clock hour, UTC) keyed off
its capture time. A bucket becomes *due* once wall-clock time passes the end of
its window, at which point the caller packages and uploads it. Window length is
configurable so the path can be exercised quickly in tests without waiting an
hour.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

from .packager import Burst, HourBucket


def _hour_key(bucket_start_s: int, window_seconds: int) -> str:
    """UTC path key. Clean ``YYYY/MM/DD/HH`` at the 1-hour window; for shorter
    windows a ``-MMSS`` suffix keeps sub-hour buckets distinct."""
    dt = datetime.fromtimestamp(bucket_start_s, tz=timezone.utc)
    key = dt.strftime("%Y/%m/%d/%H")
    if window_seconds < 3600:
        key += dt.strftime("-%M%S")
    return key


class Batcher:
    def __init__(self, cfg) -> None:
        self._window = cfg.batch.window_seconds
        self._pre_cutover_window = int(
            getattr(cfg.batch, "pre_cutover_window_seconds", 0) or 0
        )
        self._partition_cutover_ms = int(
            getattr(cfg.batch, "partition_cutover_ms", 0) or 0
        )
        # Hold a bucket an extra suppression-window past its end before flushing,
        # so a drone detection arriving up to suppression_seconds after a late
        # voice burst has landed in Cosmos before we decide to keep or strip it.
        self._grace = cfg.batch.suppression_seconds
        # Backstop: flush a bucket that has been OPEN (in RAM) this long regardless of
        # its bucket_start, so a future-dated burst (station clock AHEAD) whose window
        # never becomes wall-clock "due" can't pin audio in memory forever (and get
        # lost on restart). Measured on the monotonic clock so it can't be skewed by
        # the same bad device timestamps it guards against.
        self._max_open = cfg.batch.max_open_seconds
        self._buckets: dict[
            tuple[str, str, int, int, int, bool, str], HourBucket
        ] = {}

    def window_for(self, captured_ms: int) -> int:
        """Return this stream's proposed window before shared-marker resolution."""

        if (
            self._partition_cutover_ms
            and captured_ms < self._partition_cutover_ms
        ):
            return self._pre_cutover_window
        return self._window

    def add(
        self,
        b: Burst,
        msg_id: bytes | None = None,
        *,
        window_seconds: int | None = None,
    ) -> None:
        window = (
            self.window_for(b.captured_ms)
            if window_seconds is None
            else int(window_seconds)
        )
        if window <= 0:
            raise ValueError("archive partition window must be positive")
        captured_s = b.captured_ms // 1000
        bucket_start = (captured_s // window) * window
        # Origin and sample rate are archive semantics, not incidental metadata.
        # Mixing either would stamp the whole object with the first burst's origin
        # and encode later PCM at the wrong clock rate.  bypass_voice/src_stream
        # likewise keep one bucket on one privacy and ACK path.
        key = (
            b.device_id, b.origin, b.sample_rate, bucket_start,
            window, b.bypass_voice, b.src_stream,
        )
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = HourBucket(
                device_id=b.device_id,
                origin=b.origin,
                hour_key=_hour_key(bucket_start, window),
                opened_monotonic=time.monotonic(),
                bucket_start=bucket_start,
                bypass_voice=b.bypass_voice,
                src_stream=b.src_stream,
            )
            self._buckets[key] = bucket
        bucket.add(b, msg_id)

    def pop_due(self, now_s: float | None = None) -> list[HourBucket]:
        now_s = now_s if now_s is not None else time.time()
        mono = time.monotonic()
        due = []
        for key, bucket in list(self._buckets.items()):
            window_due = now_s >= key[3] + key[4] + self._grace
            open_too_long = (mono - bucket.opened_monotonic) >= self._max_open
            if window_due or open_too_long:
                due.append(bucket)
                del self._buckets[key]
        return due

    def pop_all(self) -> list[HourBucket]:
        buckets = list(self._buckets.values())
        self._buckets.clear()
        return buckets
