"""Per-station rolling-window buffering for Navi.

Navi's GANON detection needs a long window (~2.5 min): a single ~5 s OWA burst can
never satisfy the detection config's ``min_duration`` (20 s), so per-burst detection
always returns clear. This buffers bursts PER STATION and, every ``hop`` seconds of
new audio, emits an overlapping ``window``-second window (silence-padded across gaps
so the spectrogram time axis stays honest) to run detection on.

State is per device_id; memory is ~window * fs * 4 bytes/station (float32). Bursts
arriving out of the hop just accumulate — cheap; only a hop boundary triggers the
(heavier) detection.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import time

import numpy as np


class _Station:
    __slots__ = ("fs", "segs", "last_run", "last_pub", "net", "chan", "last_seen")

    def __init__(self, fs: float) -> None:
        self.fs = fs
        self.segs: deque = deque()   # (start_epoch: float, samples: np.ndarray float32)
        self.last_run = 0.0          # audio-end epoch of the last window we detected on
        self.last_pub = 0.0          # audio-end epoch of the last published detection
        self.net = ""
        self.chan = ""
        self.last_seen = 0.0


class Windower:
    """Buffer bursts per station; hand back an overlapping window to detect on when
    a hop is due. ``add`` is the only hot path."""

    def __init__(self, *, window_s: float, hop_s: float, min_window_s: float,
                 suppress_s: float = 0.0, evict_idle_s: float = 0.0) -> None:
        self.window_s = float(window_s)
        self.hop_s = float(hop_s)
        self.min_window_s = float(min_window_s)
        self.suppress_s = float(suppress_s)
        self.evict_idle_s = float(evict_idle_s) or (4.0 * self.window_s)
        self._st: dict[str, _Station] = {}

    @staticmethod
    def _epoch(start_time) -> float:
        return start_time.timestamp() if isinstance(start_time, datetime) else float(start_time)

    def add(self, device_id: str, preloaded):
        """Append one burst (the 7-tuple from ``burst_fields_to_signal``). Returns a
        window preloaded-tuple ``(signal, fs, start_dt, duration, dev, net, chan)`` to
        detect on when a hop is due, else ``None``."""
        signal, fs, start_time, _dur, _sta, network, channel = preloaded
        s = self._st.get(device_id)
        if s is None or s.fs != fs:            # (re)start on first sight or rate change
            s = self._st[device_id] = _Station(fs)
        s.net, s.chan = network, channel
        start_epoch = self._epoch(start_time)
        samples = np.asarray(signal, dtype=np.float32)
        s.segs.append((start_epoch, samples))
        latest_end = start_epoch + len(samples) / fs
        # Idle eviction is based on process wall time, not capture time.  Live
        # sources can legitimately arrive late (for example while a durable
        # upstream queue drains); comparing their capture timestamp with
        # ``time.time()`` would evict a healthy station on the first empty poll.
        s.last_seen = time.time()

        cutoff = latest_end - self.window_s     # trim segments fully older than the window
        while s.segs and (s.segs[0][0] + len(s.segs[0][1]) / fs) <= cutoff:
            s.segs.popleft()
        if not s.segs:
            return None

        buf_start = s.segs[0][0]
        span = latest_end - buf_start
        if span < self.min_window_s:            # not enough window yet
            return None
        if (latest_end - s.last_run) < self.hop_s:   # hop not due
            return None
        s.last_run = latest_end
        return self._build(device_id, s, buf_start, latest_end)

    def _build(self, device_id: str, s: _Station, t0: float, t1: float):
        fs = s.fs
        n = int(round((t1 - t0) * fs))
        buf = np.zeros(n, dtype=np.float32)     # gaps are silence -> honest time axis
        for start_epoch, samples in s.segs:
            off = int(round((start_epoch - t0) * fs))
            if off < 0:                          # segment starts before window (overlap trim)
                samples = samples[-off:]
                off = 0
            end = off + len(samples)
            if end > n:
                samples = samples[: n - off]
                end = n
            if off < n and len(samples):
                buf[off:end] = samples
        start_dt = datetime.fromtimestamp(t0, tz=timezone.utc)
        return (buf, fs, start_dt, (t1 - t0), device_id, s.net, s.chan)

    def should_publish(self, device_id: str, at_epoch: float) -> bool:
        """Suppress re-publishing the same station's detection within ``suppress_s``
        (overlapping windows re-see a persistent event every hop). suppress_s=0 =>
        stream a detection every hop it's present."""
        s = self._st.get(device_id)
        if s is None:
            return True
        if self.suppress_s and (at_epoch - s.last_pub) < self.suppress_s:
            return False
        s.last_pub = at_epoch
        return True

    def evict_idle(self, now_epoch: float) -> None:
        """Drop stations with no burst for evict_idle_s (frees buffer memory)."""
        dead = [d for d, s in self._st.items() if (now_epoch - s.last_seen) > self.evict_idle_s]
        for d in dead:
            del self._st[d]
