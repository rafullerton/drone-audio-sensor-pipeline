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

    async def _handle(self, msg_id: str, detection: dict) -> None:
        detection_id = detection.get("detection_id", "")
        if self._dedup.is_duplicate(detection_id):
            log.debug("duplicate detection %s; skipping", detection_id)
            await self._consumer.ack(msg_id)
            return

        event = build_event(detection, self._cfg.cot)
        if event is None:
            log.warning("detection %s has no location; dropping (no CoT point)", detection_id)
            await self._consumer.ack(msg_id)
            return

        summary = (
            f"{event.callsign} @ {event.lat:.4f},{event.lon:.4f} :: {event.remarks}"
        )
        ok = await self._sink.send(event.uid, event.to_xml_bytes(), summary)
        if ok:
            self._sent += 1
            await self._consumer.ack(msg_id)
        else:
            # leave unacked for redelivery (e.g. TAK socket down)
            log.warning("sink failed for %s; will redeliver", event.uid)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            batch = await self._consumer.read()
            for msg_id, detection in batch:
                try:
                    await self._handle(msg_id, detection)
                except Exception as e:
                    log.error("detection %s failed: %s", msg_id, e)
                    await self._consumer.ack(msg_id)

    async def close(self) -> None:
        await self._consumer.close()
        await self._sink.close()
