"""Per-feed live bridge.

For one webcam feed, in its own thread:
  1. open the live stream (yt-dlp -> ffmpeg) and read 5-second 16 kHz mono bursts
  2. POST each burst to the Azure ingest (origin=webcam), tagged with the feed's
     position + site label
  3. periodically send synthesized SoH telemetry to IoT Hub

A live webcam is near-real-time, so each burst's captured timestamp is wall-clock
``now`` (unlike the Shaw bridge, which reconstructs timestamps from a lagging
cursor over stored QST clips). When the stream ends or errors, the thread waits
``reconnect_delay_s`` and reopens it.
"""

from __future__ import annotations

import logging
import threading
import time

from .audio_source import mock_bursts, stream_bursts
from .feeds import Feed
from .ingest_client import IngestClient
from .management import build_management
from .soh import SohSynth

log = logging.getLogger("webcam.bridge")


class FeedBridge:
    def __init__(self, cfg, feed: Feed, ingest: IngestClient, soh: SohSynth) -> None:
        self._cfg = cfg
        self._feed = feed
        self._ingest = ingest
        self._soh = soh
        self.device_id = feed.device_id
        self._seq = 0
        self._frames = 0
        self._last_telemetry = 0.0
        self._mgmt = build_management(cfg, self.device_id, self._on_command)

    def _on_command(self, name: str, payload: dict) -> None:
        log.info("[%s] command: %s %s", self.device_id, name, payload)

    def _bursts(self, stop: threading.Event):
        rate = self._cfg.feed.target_rate
        burst_s = self._cfg.feed.burst_seconds
        if self._cfg.mock_audio:
            return mock_bursts(rate=rate, burst_seconds=burst_s, stop=stop,
                               seed=abs(hash(self.device_id)) % (1 << 31))
        return stream_bursts(self._feed.url, fmt=self._cfg.feed.ytdlp_format,
                             rate=rate, burst_seconds=burst_s, stop=stop,
                             client=self._cfg.feed.ytdlp_client)

    def _consume(self, stop: threading.Event) -> int:
        rate = self._cfg.feed.target_rate
        duration_ms = int(self._cfg.feed.burst_seconds * 1000)
        # Log a heartbeat roughly once a minute so a healthy stream is visible.
        log_every = max(1, int(60.0 / max(self._cfg.feed.burst_seconds, 1.0)))
        emitted = 0
        fails = 0
        for pcm in self._bursts(stop):
            if stop.is_set():
                break
            self._seq += 1
            ok = self._ingest.post_burst(
                device_id=self.device_id, seq=self._seq,
                captured_ms=int(time.time() * 1000),
                pcm16=pcm, sample_rate=rate, duration_ms=duration_ms,
                lat=self._feed.lat, lon=self._feed.lon, site=self._feed.site,
            )
            if ok:
                self._frames += 1
                emitted += 1
            else:
                fails += 1
            if emitted and emitted % log_every == 0:
                log.info("[%s] streaming: +%d bursts posted (seq=%d, post_fails=%d)",
                         self.device_id, emitted, self._seq, fails)
            self._maybe_telemetry()
        return emitted

    def _maybe_telemetry(self) -> None:
        now = time.monotonic()
        if now - self._last_telemetry < self._cfg.management.telemetry_interval_s:
            return
        soh = self._soh.telemetry(
            self.device_id, frames_sent=self._frames, last_seq=self._seq,
            lat=self._feed.lat, lon=self._feed.lon,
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
        log.info("[%s] bridge up (%s)", self.device_id, self._feed.site)
        while not stop.is_set():
            try:
                n = self._consume(stop)
                log.info("[%s] stream closed after %d bursts (seq=%d)", self.device_id, n, self._seq)
            except Exception as e:
                log.warning("[%s] stream failed: %s", self.device_id, e)
            if not stop.is_set():
                stop.wait(self._cfg.feed.reconnect_delay_s)
        self._mgmt.close()
