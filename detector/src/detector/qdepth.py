"""Queue-depth metrics emitter — the pipeline's missing observability.

Logs are emitted when work is *processed*; they never show what is *stuck*. So a
backed-up stream (or a consumer that's claimed entries and stopped acking) is
invisible to every per-event log line. This task closes that gap: every
``interval_s`` it reads ``XLEN`` per stream and each consumer group's pending
(unacked) count, and emits ONE structured ``qdepth`` line. Low volume (one line
per interval) and exactly the signal an autoscaling control loop needs to detect
backlog and a runaway consumer (e.g. a PEL climbing into the hundreds of
thousands) before it shows up as latency — or never shows up at all.
"""

from __future__ import annotations

import asyncio
import logging

import redis.asyncio as aioredis

log = logging.getLogger("detector.qdepth")

# Whole-pipeline streams (not just the detector's) — the point is end-to-end
# visibility from one always-on place. Override with QDEPTH_STREAMS.
DEFAULT_STREAMS = (
    # audio_bursts_raw retired: the voice gate is a parallel consumer of audio_bursts.
    "audio_bursts",
    "audio_bursts_8k",
    "detection_candidates",
    "detections",
)


class QDepthMonitor:
    def __init__(self, url: str, streams: tuple[str, ...], interval_s: int = 30) -> None:
        self._url = url
        self._streams = streams
        self._interval = interval_s
        self._client: aioredis.Redis | None = None

    async def run(self, stop: asyncio.Event) -> None:
        self._client = aioredis.from_url(self._url, decode_responses=True)
        log.info("qdepth monitor up: streams=%s interval=%ss",
                 ",".join(self._streams), self._interval)
        while not stop.is_set():
            try:
                await self._emit()
            except Exception as e:  # never let monitoring crash the detector
                log.warning("qdepth poll failed: %s", e)
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                pass
        try:
            await self._client.aclose()
        except Exception:  # pragma: no cover
            pass

    async def _emit(self) -> None:
        parts: list[str] = []
        for s in self._streams:
            try:
                xlen = await self._client.xlen(s)
            except Exception:
                continue  # stream may not exist yet
            groups = []
            try:
                for g in await self._client.xinfo_groups(s):
                    groups.append("%s:pel=%s" % (g.get("name"), g.get("pending")))
            except Exception:
                pass
            parts.append("%s=%d[%s]" % (s, xlen, ",".join(groups)))
        if parts:
            log.info("qdepth %s", " ".join(parts))
