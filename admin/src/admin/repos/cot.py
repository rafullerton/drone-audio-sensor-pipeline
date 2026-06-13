"""Reader for the ``cot_received`` Redis stream (written by tak_receiver).

The TAK tab is a transport diagnostic: it shows the CoT events the receiver
actually parsed off the wire from tak_publisher (sink=tak). String-only stream,
so decode_responses=True is fine.
"""

from __future__ import annotations

import logging

log = logging.getLogger("admin.cot")


class CotReceivedRepo:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._r = None

    async def connect(self) -> None:
        import redis.asyncio as aioredis

        self._r = aioredis.from_url(self._cfg.redis_url, decode_responses=True)
        await self._r.ping()
        log.info("cot_received reader: stream=%s", self._cfg.cot_stream)

    async def recent(self, count: int = 200) -> list[dict]:
        if self._r is None:
            return []
        out: list[dict] = []
        for msg_id, fields in await self._r.xrevrange(self._cfg.cot_stream, count=count):
            fields["_id"] = msg_id
            out.append(fields)
        return out

    async def close(self) -> None:
        if self._r is not None:
            await self._r.aclose()
            self._r = None
