"""Per-station live-pull bridge.

For one Shaw station, in its own thread:
  1. pull a window of audio from QST (or synthesize, in mock mode), staying
     ``lag_seconds`` behind real time
  2. chop it into 5-second bursts and POST each to the Azure ingest
  3. periodically send synthesized SoH telemetry to IoT Hub

QST serves whole stored clips overlapping the window, so exact sample alignment
isn't required; the cursor advances by the number of whole bursts emitted.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np

from .ingest_client import IngestClient
from .locations import device_id_for, location_for
from .management import build_management
from .soh import SohSynth

log = logging.getLogger("shaw.bridge")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _resample(pcm: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst or len(pcm) == 0:
        return pcm
    n = int(round(len(pcm) * dst / src))
    xt = np.linspace(0.0, 1.0, num=len(pcm), endpoint=False)
    yt = np.linspace(0.0, 1.0, num=n, endpoint=False)
    return np.interp(yt, xt, pcm.astype(np.float32)).astype(np.int16)


class StationBridge:
    def __init__(self, cfg, short_id: str, qst, ingest: IngestClient, soh: SohSynth) -> None:
        self._cfg = cfg
        self._short = short_id
        self._qst = qst
        self._ingest = ingest
        self._soh = soh
        self.device_id = device_id_for(short_id)
        loc = location_for(short_id) or (0.0, 0.0, f"ARGOS - {short_id}")
        self._lat, self._lon, self._site = loc
        self._seq = 0
        self._frames = 0
        self._last_telemetry = 0.0
        self._mgmt = build_management(cfg, self.device_id, self._on_command)
        # Start a window behind real time.
        self._cursor = _now() - timedelta(seconds=cfg.pull.lag_seconds + cfg.pull.window_seconds)

    def _on_command(self, name: str, payload: dict) -> None:
        log.info("[%s] command: %s %s", self.device_id, name, payload)

    # ---- audio acquisition ----
    def _pull_window(self, start: datetime, end: datetime) -> tuple[np.ndarray, int]:
        if self._cfg.mock_audio:
            sr = 8000
            n = int((end - start).total_seconds() * sr)
            # Low-level ambient with an occasional tonal blip (cheap stand-in).
            rng = np.random.default_rng(self._seq + abs(hash(self._short)) % 1000)
            sig = (rng.standard_normal(n) * 600).astype(np.int16)
            return sig, sr
        return self._qst.fetch_audio(self._short, start, end)

    def _emit_bursts(self, pcm: np.ndarray, sr: int, window_start: datetime,
                     stop: threading.Event | None = None) -> int:
        burst_n = int(self._cfg.pull.burst_seconds * sr)
        if burst_n <= 0 or len(pcm) < burst_n:
            return 0
        target = self._cfg.pull.target_rate
        total = len(pcm) // burst_n
        # Pace only a small frontier-sized batch (we're caught up): spacing the
        # POSTs ~burst_seconds apart makes bursts ARRIVE one-per-5s like a phone,
        # so the live spectrogram is smooth instead of clumped. A larger backlog
        # means we're behind — flush it fast to catch up, never throttle.
        pace = (self._cfg.pull.pace_emission and stop is not None
                and total <= self._cfg.pull.pace_max_bursts)
        emitted = 0
        for i in range(total):
            chunk = pcm[i * burst_n : (i + 1) * burst_n]
            out_sr = sr
            if target and target != sr:
                chunk = _resample(chunk, sr, target)
                out_sr = target
            captured = window_start + timedelta(seconds=i * self._cfg.pull.burst_seconds)
            self._seq += 1
            ok = self._ingest.post_burst(
                device_id=self.device_id, seq=self._seq,
                captured_ms=int(captured.timestamp() * 1000),
                pcm16=chunk, sample_rate=out_sr,
                duration_ms=int(self._cfg.pull.burst_seconds * 1000),
                lat=self._lat, lon=self._lon, site=self._site,
            )
            if ok:
                self._frames += 1
                emitted += 1
            if pace and i < total - 1:
                stop.wait(self._cfg.pull.burst_seconds)  # space arrivals ~5 s apart
                if stop.is_set():
                    break
        return emitted

    def _maybe_telemetry(self) -> None:
        now = time.monotonic()
        if now - self._last_telemetry < self._cfg.management.telemetry_interval_s:
            return
        soh = self._soh.telemetry(
            self.device_id, frames_sent=self._frames, last_seq=self._seq,
            lat=self._lat, lon=self._lon,
        )
        try:
            self._mgmt.send_telemetry(soh)
        except Exception as e:
            log.warning("[%s] telemetry failed: %s", self.device_id, e)
        self._last_telemetry = now

    def run(self, stop: threading.Event) -> None:
        try:
            self._mgmt.connect()
        except Exception as e:
            log.error("[%s] management connect failed: %s", self.device_id, e)
        log.info("[%s] bridge up (%s)", self.device_id, self._site)
        while not stop.is_set():
            end = min(self._cursor + timedelta(seconds=self._cfg.pull.window_seconds),
                      _now() - timedelta(seconds=self._cfg.pull.lag_seconds))
            if end <= self._cursor:
                stop.wait(self._cfg.pull.poll_interval_s)
                continue
            errored = False
            cycle_start = time.monotonic()
            try:
                pcm, sr = self._pull_window(self._cursor, end)
            except Exception as e:
                log.warning("[%s] pull failed: %s", self.device_id, e)
                pcm, sr = np.zeros(0, dtype=np.int16), 8000
                errored = True
            n = self._emit_bursts(pcm, sr, self._cursor, stop)
            if n:
                self._cursor += timedelta(seconds=n * self._cfg.pull.burst_seconds)
                log.info("[%s] +%d bursts (cursor=%s)", self.device_id, n, self._cursor.strftime("%H:%M:%S"))
            elif errored or len(pcm) > 0:
                # Don't advance the cursor. Two cases, both "retry this window":
                #  - errored: transient pull failure (timeout/5xx) — retry.
                #  - len(pcm) > 0 but < one burst: a partial sliver at QST's live
                #    frontier (the window outran what QST has stored yet). Waiting
                #    lets it fill to a full burst next poll instead of skipping it,
                #    which is what makes a tight lag_seconds lossless.
                # `end` is capped at cursor+window_seconds, so a held cursor never
                # grows the window unbounded and the bridge catches up once data lands.
                pass
            else:
                self._cursor = end  # QST confirmed no audio (404/empty body): real gap, skip
            self._maybe_telemetry()
            # Paced emission already consumed real time spreading the POSTs, so
            # subtract it from the poll wait — total cadence stays ~poll_interval
            # (no double-wait that would halve throughput), and a fast catch-up
            # flush still gets the full poll_interval before the next window.
            elapsed = time.monotonic() - cycle_start
            stop.wait(max(0.0, self._cfg.pull.poll_interval_s - elapsed))
        self._mgmt.close()
