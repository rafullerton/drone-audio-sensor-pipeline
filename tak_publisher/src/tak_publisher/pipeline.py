"""TAK publisher pipeline: consume detection -> dedup -> build CoT -> sink.

A detection is acked only after the sink reports success, so a failed TAK write
(or any sink error) leaves it for redelivery. With the drop/file sinks "success"
is immediate; with the TAK sink it means the bytes were written to the socket.
"""

from __future__ import annotations

import asyncio
import logging

from .config import Config
from .consumer import DetectionConsumer
from .cot import build_event
from .dedup import Dedup
from .sinks import build_sink

log = logging.getLogger("tak_publisher")


class TakPublisher:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._consumer = DetectionConsumer(cfg)
        self._sink = build_sink(cfg)
        self._dedup = Dedup(cfg.dedup_window_seconds, cfg.dedup_cache_size)
        self._sent = 0

    async def start(self) -> None:
        await self._consumer.connect()
        await self._sink.connect()
        log.info("tak publisher up: sink=%s", self._sink.name)

    async def _handle(self, msg_id: str, detection: dict) -> bool:
        """Process one detection. Returns True if the message should be acked
        (sent / duplicate / dropped), False to leave it unacked for redelivery
        (e.g. the TAK socket is down). The caller acks the batch in one round-trip."""
        detection_id = detection.get("detection_id", "")
        if self._dedup.is_duplicate(detection_id):
            log.debug("duplicate detection %s; skipping", detection_id)
            return True

        event = build_event(detection, self._cfg.cot)
        if event is None:
            log.warning("detection %s has no location; dropping (no CoT point)", detection_id)
            return True

        summary = (
            f"{event.callsign} @ {event.lat:.4f},{event.lon:.4f} :: {event.remarks}"
        )
        ok = await self._sink.send(event.uid, event.to_xml_bytes(), summary)
        if ok:
            self._sent += 1
            self._dedup.mark(detection_id)  # only a SENT event is a future duplicate
            return True
        # leave unacked for redelivery (e.g. TAK socket down)
        log.warning("sink failed for %s; will redeliver", event.uid)
        return False

    async def _process_batch(self, batch: list[tuple[str, dict]]) -> None:
        ack_ids: list[str] = []
        for msg_id, detection in batch:
            try:
                if await self._handle(msg_id, detection):
                    ack_ids.append(msg_id)
            except Exception as e:
                log.error("detection %s failed: %s", msg_id, e)
                ack_ids.append(msg_id)  # ack on hard error so it isn't redelivered forever
        # One XACK for the whole read instead of one per detection.
        await self._consumer.ack_many(ack_ids)

    async def run(self, stop: asyncio.Event) -> None:
        import time as _time

        next_maintenance = 0.0  # run immediately on startup
        while not stop.is_set():
            if _time.monotonic() >= next_maintenance:
                # Redeliver our own unacked failures + adopt dead consumers'
                # orphans — '>' reads never revisit either.
                await self._process_batch(await self._consumer.read_pending())
                await self._process_batch(
                    await self._consumer.reclaim_orphans(self._cfg.redis.reclaim_idle_ms)
                )
                next_maintenance = _time.monotonic() + self._cfg.redis.redeliver_interval_s
            await self._process_batch(await self._consumer.read())

    async def close(self) -> None:
        await self._consumer.close()
        await self._sink.close()
