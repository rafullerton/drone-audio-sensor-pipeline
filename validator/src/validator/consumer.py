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

    async def _reclaim(self) -> list[Candidate]:
        """Claim candidates orphaned by a crashed/restarted replica (delivered
        but idle > reclaim_idle_ms). The pipeline acks every entry it touches
        (even on failure), so reclaimed entries can't poison-loop. Entries whose
        stream data was trimmed away come back empty — ack those to drop them
        from the PEL."""
        try:
            res = await self._client.xautoclaim(
                self._cfg.candidates_stream, self._cfg.group, self._cfg.consumer,
                min_idle_time=self._cfg.reclaim_idle_ms, start_id="0-0",
                count=self._cfg.batch_count,
            )
        except Exception as e:  # XAUTOCLAIM unsupported / transient — skip
            log.debug("xautoclaim skipped: %s", e)
            return []
        msgs = res[1] if len(res) > 1 else []
        deleted = res[2] if len(res) > 2 else []
        for mid in deleted or []:
            await self.ack(mid)
        out: list[Candidate] = []
        for msg_id, f in msgs or []:
            if f:
                out.append(Candidate(msg_id=msg_id, fields=f, flac=f.get(b"audio", b"")))
            else:
                await self.ack(msg_id)  # data gone -> drop from PEL
        if out:
            log.info("reclaimed %d orphaned candidate(s)", len(out))
        return out

    async def read(self) -> list[Candidate]:
        assert self._client is not None
        out: list[Candidate] = await self._reclaim()
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group, self._cfg.consumer, {self._cfg.candidates_stream: ">"},
                count=self._cfg.batch_count, block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            return out
        for _stream, entries in resp or []:
            for msg_id, f in entries:
                out.append(Candidate(msg_id=msg_id, fields=f, flac=f.get(b"audio", b"")))
        return out

    async def ack(self, msg_id: bytes) -> None:
        if self._client is not None:
            await self._client.xack(self._cfg.candidates_stream, self._cfg.group, msg_id)

    async def ack_batch(self, msg_ids: list[bytes]) -> None:
        """One XACK for the whole read instead of one per candidate — fewer Redis
        round-trips (the per-op count is what pins the C1)."""
        if msg_ids and self._client is not None:
            await self._client.xack(self._cfg.candidates_stream, self._cfg.group, *msg_ids)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
