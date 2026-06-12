"""Consumes the confirmed-detections stream."""

from __future__ import annotations

import logging

import redis.asyncio as aioredis

log = logging.getLogger("tak_publisher.consumer")


class DetectionConsumer:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=True)
        await self._client.ping()
        try:
            await self._client.xgroup_create(
                self._cfg.detections_stream, self._cfg.group, id="0", mkstream=True
            )
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        log.info("consuming %s (group=%s)", self._cfg.detections_stream, self._cfg.group)

    async def read(self) -> list[tuple[str, dict]]:
        assert self._client is not None
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group, self._cfg.consumer, {self._cfg.detections_stream: ">"},
                count=self._cfg.batch_count, block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            return []
        out: list[tuple[str, dict]] = []
        for _stream, entries in resp or []:
            for msg_id, fields in entries:  # decode_responses=True -> str dict
                out.append((msg_id, fields))
        return out

    async def ack(self, msg_id: str) -> None:
        if self._client is not None:
            await self._client.xack(self._cfg.detections_stream, self._cfg.group, msg_id)

    async def ack_many(self, msg_ids: list[str]) -> None:
        """Ack a whole batch in one XACK round-trip (XACK takes many ids)."""
        if self._client is not None and msg_ids:
            await self._client.xack(self._cfg.detections_stream, self._cfg.group, *msg_ids)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
