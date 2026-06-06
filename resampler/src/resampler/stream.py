"""Redis plumbing: read the 16 kHz source group, write the 8 kHz dest stream.

One client serves both. Source messages are acked only after the resampled
burst is published, so a crash redelivers rather than drops.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis

log = logging.getLogger("resampler.stream")


class StreamPump:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.redis_url, decode_responses=False)
        await self._client.ping()
        try:
            await self._client.xgroup_create(
                self._cfg.source_stream, self._cfg.group, id="0", mkstream=True
            )
            log.info("created consumer group %s", self._cfg.group)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        log.info(
            "resampler connected: %s -> %s (group=%s)",
            self._cfg.source_stream,
            self._cfg.dest_stream,
            self._cfg.group,
        )

    async def read(self) -> list[tuple[bytes, dict]]:
        assert self._client is not None, "connect() first"
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group,
                self._cfg.consumer,
                {self._cfg.source_stream: ">"},
                count=self._cfg.batch_count,
                block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            # Blocking read hit the socket timeout with no new messages — idle.
            return []
        out: list[tuple[bytes, dict]] = []
        for _stream, entries in resp or []:
            for msg_id, fields in entries:
                out.append((msg_id, fields))
        return out

    async def publish(self, fields: dict) -> bytes:
        assert self._client is not None, "connect() first"
        return await self._client.xadd(
            self._cfg.dest_stream, fields, maxlen=self._cfg.dest_maxlen, approximate=True
        )

    async def ack(self, msg_ids: list[bytes]) -> None:
        if msg_ids and self._client is not None:
            await self._client.xack(self._cfg.source_stream, self._cfg.group, *msg_ids)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
