"""Consumes AE candidates from the candidates stream."""

from __future__ import annotations

import logging
from dataclasses import dataclass

import redis.asyncio as aioredis

log = logging.getLogger("validator.consumer")


@dataclass
class Candidate:
    msg_id: bytes
    fields: dict  # raw bytes fields (carried through to the detection event)
    flac: bytes


class CandidateConsumer:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        try:
            await self._client.xgroup_create(
                self._cfg.candidates_stream, self._cfg.group, id="0", mkstream=True
            )
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        log.info("validator consuming %s (group=%s)", self._cfg.candidates_stream, self._cfg.group)

    async def read(self) -> list[Candidate]:
        assert self._client is not None
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group, self._cfg.consumer, {self._cfg.candidates_stream: ">"},
                count=self._cfg.batch_count, block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            return []
        out: list[Candidate] = []
        for _stream, entries in resp or []:
            for msg_id, f in entries:
                out.append(Candidate(msg_id=msg_id, fields=f, flac=f.get(b"audio", b"")))
        return out

    async def ack(self, msg_id: bytes) -> None:
        if self._client is not None:
            await self._client.xack(self._cfg.candidates_stream, self._cfg.group, msg_id)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
