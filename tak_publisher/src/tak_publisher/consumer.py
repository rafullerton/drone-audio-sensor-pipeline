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

    async def read_pending(self) -> list[tuple[str, dict]]:
        """This consumer's own PEL — entries delivered to us but never acked
        (failed sends). '>' reads never revisit them; id '0' returns them."""
        assert self._client is not None
        resp = await self._client.xreadgroup(
            self._cfg.group, self._cfg.consumer, {self._cfg.detections_stream: "0"},
            count=self._cfg.batch_count,
        )
        out: list[tuple[str, dict]] = []
        for _stream, entries in resp or []:
            for msg_id, fields in entries:
                if fields:  # trimmed entries come back with empty fields
                    out.append((msg_id, fields))
        return out

    async def reclaim_orphans(self, min_idle_ms: int) -> list[tuple[str, dict]]:
        """Adopt pending entries stuck on dead consumers (restart churn under
        per-replica consumer names). Redis 6.0 has no XAUTOCLAIM: XPENDING
        oldest-first, filter idle client-side, XCLAIM the survivors; entries
        trimmed from the stream return no fields — ack to clear the dangling
        PEL ref (same pattern as the archiver/validator)."""
        assert self._client is not None
        pend = await self._client.xpending_range(
            self._cfg.detections_stream, self._cfg.group, min="-", max="+", count=1000
        )
        old = [p for p in pend if int(p.get("time_since_delivered", 0)) >= min_idle_ms]
        if not old:
            return []
        ids = [p["message_id"] for p in old]
        claimed = await self._client.xclaim(
            self._cfg.detections_stream, self._cfg.group, self._cfg.consumer, min_idle_ms, ids
        )
        out: list[tuple[str, dict]] = []
        returned: set = set()
        gone: list = []
        for item in claimed or []:
            if not item or item[0] is None:
                continue
            msg_id, fields = item
            returned.add(msg_id)
            if fields:
                out.append((msg_id, fields))
            else:
                gone.append(msg_id)
        gone.extend(i for i in ids if i not in returned)
        if gone:
            await self._client.xack(self._cfg.detections_stream, self._cfg.group, *gone)
        if out:
            log.info("reclaimed %d orphaned detection(s) from dead consumers", len(out))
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
