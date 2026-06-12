"""Redis plumbing: read the 16 kHz source group, write the 8 kHz dest stream.

One client serves both. Source messages are acked only after the resampled
burst is published, so a crash redelivers rather than drops.
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("resampler.stream")


def _dec(v) -> str:
    return v.decode() if isinstance(v, bytes) else v


class StreamPump:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client: aioredis.Redis | None = None
        self._last_maintenance = 0.0  # monotonic; 0.0 -> run on first read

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

    async def _reclaim(self) -> list[tuple[bytes, dict]]:
        """Claim bursts orphaned by a crashed/restarted/scaled-down replica
        (delivered but idle > reclaim_idle_ms) and purge PEL refs to entries the
        stream has already trimmed. Returns (msg_id, fields) tuples shaped like
        read()'s output so the caller transforms/publishes them identically.

        Redis 6.0 (the Azure Gov ceiling) has no XAUTOCLAIM and does NOT
        auto-purge PEL refs to trimmed entries, so this is the explicit
        XPENDING -> XCLAIM dance (same pattern as the validator). XCLAIM's
        min-idle still protects genuinely in-flight entries. Entries whose data
        was trimmed come back as (None, None) — those are XACKed by original id
        to clear the dangling ref."""
        out: list[tuple[bytes, dict]] = []
        scanned = 0
        while scanned < 10_000:
            pend = await self._client.xpending_range(
                self._cfg.source_stream, self._cfg.group, min="-", max="+", count=200
            )
            if not pend:
                break
            old = [p for p in pend if int(p.get("time_since_delivered", 0)) >= self._cfg.reclaim_idle_ms]
            if not old:
                break  # remaining pending are live/recent — leave them to their consumers
            ids = [p["message_id"] for p in old]
            scanned += len(ids)
            claimed = await self._client.xclaim(
                self._cfg.source_stream, self._cfg.group, self._cfg.consumer,
                self._cfg.reclaim_idle_ms, ids,
            )
            existing = set()
            for msg_id, fields in claimed:
                if msg_id is None or fields is None:
                    continue  # trimmed from the stream — cleared below
                existing.add(msg_id)
                out.append((msg_id, fields))
            dangling = [i for i in ids if i not in existing]
            if dangling:
                await self._client.xack(self._cfg.source_stream, self._cfg.group, *dangling)
            if len(old) < len(pend):
                break  # reached the live boundary — older orphans all handled
        if scanned:
            log.info(
                "reclaim: scanned=%d reprocessing=%d trimmed-purged=%d",
                scanned, len(out), scanned - len(out),
            )
        return out

    async def _sweep_dead_consumers(self) -> None:
        """Delete group consumers left behind by dead replicas. Per-replica
        hostname consumer names (needed for distribution) mean every
        restart/scale-down strands a name in the group forever. Only consumers
        with NO pending entries are removed (the reclaim above empties dead ones
        first), so nothing is dropped."""
        cons = await self._client.xinfo_consumers(self._cfg.source_stream, self._cfg.group)
        removed = 0
        for c in cons:
            c = {_dec(k): v for k, v in c.items()}
            name = _dec(c.get("name"))
            if name == self._cfg.consumer:
                continue
            if int(c.get("pending") or 0) == 0 and int(c.get("idle") or 0) >= self._cfg.sweep_idle_ms:
                await self._client.xgroup_delconsumer(
                    self._cfg.source_stream, self._cfg.group, name
                )
                removed += 1
        if removed:
            log.info("swept %d dead consumer(s) from group %s", removed, self._cfg.group)

    async def _maintenance(self) -> list[tuple[bytes, dict]]:
        """Reclaim + sweep, on startup then every maintenance_interval_s.
        Best-effort: a maintenance error must never take the read loop down."""
        now = time.monotonic()
        if self._last_maintenance and now - self._last_maintenance < self._cfg.maintenance_interval_s:
            return []
        self._last_maintenance = now
        try:
            out = await self._reclaim()
            await self._sweep_dead_consumers()
            return out
        except Exception as e:
            log.warning("PEL maintenance failed (continuing): %s", e)
            return []

    async def read(self) -> list[tuple[bytes, dict]]:
        assert self._client is not None, "connect() first"
        out: list[tuple[bytes, dict]] = await self._maintenance()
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
            return out
        for _stream, entries in resp or []:
            for msg_id, fields in entries:
                out.append((msg_id, fields))
        return out

    async def publish(self, fields: dict) -> bytes:
        assert self._client is not None, "connect() first"
        return await self._client.xadd(
            self._cfg.dest_stream, fields, maxlen=self._cfg.dest_maxlen, approximate=True
        )

    async def publish_many(self, fields_list: list[dict]) -> None:
        """Pipeline ALL XADDs to the dest stream in ONE round-trip (was one XADD
        per burst — a round-trip flood). Order within the batch is preserved."""
        assert self._client is not None, "connect() first"
        if not fields_list:
            return
        pipe = self._client.pipeline(transaction=False)
        for f in fields_list:
            pipe.xadd(self._cfg.dest_stream, f, maxlen=self._cfg.dest_maxlen, approximate=True)
        await pipe.execute()

    async def ack(self, msg_ids: list[bytes]) -> None:
        if msg_ids and self._client is not None:
            await self._client.xack(self._cfg.source_stream, self._cfg.group, *msg_ids)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
