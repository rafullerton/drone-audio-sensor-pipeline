"""Detection-id dedup — bounded LRU with a time window.

Detections already fire at most once per device per suppression window, but a
crash/redelivery can re-present the same detection_id; this drops the duplicate
so an operator doesn't get a second marker for the same event.
"""

from __future__ import annotations

import time
from collections import OrderedDict


class Dedup:
    def __init__(self, window_seconds: int, cache_size: int) -> None:
        self._window = window_seconds
        self._size = cache_size
        self._seen: OrderedDict[str, float] = OrderedDict()

    def is_duplicate(self, detection_id: str) -> bool:
        if not detection_id:
            return False
        now = time.monotonic()
        self._evict(now)
        if detection_id in self._seen:
            self._seen.move_to_end(detection_id)
            return True
        self._seen[detection_id] = now
        if len(self._seen) > self._size:
            self._seen.popitem(last=False)
        return False

    def _evict(self, now: float) -> None:
        cutoff = now - self._window
        while self._seen:
            oldest_id, ts = next(iter(self._seen.items()))
            if ts >= cutoff:
                break
            self._seen.popitem(last=False)
