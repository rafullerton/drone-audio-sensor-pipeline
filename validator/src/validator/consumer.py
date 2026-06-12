"""Consumes AE candidates from the candidates stream."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

import redis.asyncio as aioredis

log = logging.getLogger("validator.consumer")


@dataclass
class Candidate:
    msg_id: bytes
    fields: dict  # raw bytes fields (carried through to the detection event)
    flac: bytes


def _dec(v) -> str:
    return v.decode() if isinstance(v, bytes) else v


class CandidateConsumer:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None
        self._last_maintenance = 0.0  # monotonic; 0.0 -> run on first read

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
        """Claim candidates orphaned by a crashed/restarted/scaled-down replica
        (delivered but idle > reclaim_idle_ms) and purge PEL refs to entries the
        stream has already trimmed.

        Redis 6.0 (the Azure Gov ceiling) has no XAUTOCLAIM and does NOT
        auto-purge PEL refs to trimmed entries, so this is the explicit
        XPENDING -> XCLAIM dance (same pattern as the archiver's
        reclaim_orphans; the old XAUTOCLAIM call here was a silent no-op and
        the group accumulated hundreds of orphans). XCLAIM's min-idle still
        protects genuinely in-flight entries. Entries whose data was trimmed
        come back as (None, None) — those are XACKed by original id to clear
        the dangling ref."""
        out: list[Candidate] = []
        scanned = 0
        while scanned < 10_000:
            # Redis 6.0 has no XPENDING ... IDLE filter — fetch oldest-first and
            # filter on time_since_delivered client-side.
            pend = await self._client.xpending_range(
                self._cfg.candidates_stream, self._cfg.group, min="-", max="+", count=200
            )
            if not pend:
                break
            old = [p for p in pend if int(p.get("time_since_delivered", 0)) >= self._cfg.reclaim_idle_ms]
            if not old:
                break  # remaining pending are live/recent — leave them to their consumers
            ids = [p["message_id"] for p in old]
            scanned += len(ids)
            claimed = await self._client.xclaim(
                self._cfg.candidates_stream, self._cfg.group, self._cfg.consumer,
                self._cfg.reclaim_idle_ms, ids,
            )
            existing = set()
            for msg_id, f in claimed:
                if msg_id is None or f is None:
                    continue  # trimmed from the stream — cleared below
                existing.add(msg_id)
                out.append(Candidate(msg_id=msg_id, fields=f, flac=f.get(b"audio", b"")))
            dangling = [i for i in ids if i not in existing]
            if dangling:
                await self._client.xack(self._cfg.candidates_stream, self._cfg.group, *dangling)
            if len(old) < len(pend):
                break  # reached the live boundary — older orphans all handled
        if scanned:
            log.info(
                "reclaim: scanned=%d revalidating=%d trimmed-purged=%d",
                scanned, len(out), scanned - len(out),
            )
        return out

    async def _sweep_dead_consumers(self) -> None:
        """Delete group consumers left behind by dead replicas. Per-replica
        hostname consumer names (needed for distribution) mean every
        restart/scale-down strands a name in the group forever — 188 had
        accumulated. Only consumers with NO pending entries are removed (the
        reclaim above empties dead ones first), so nothing is dropped."""
        cons = await self._client.xinfo_consumers(self._cfg.candidates_stream, self._cfg.group)
        removed = 0
        for c in cons:
            c = {_dec(k): v for k, v in c.items()}
            name = _dec(c.get("name"))
            if name == self._cfg.consumer:
                continue
            if int(c.get("pending") or 0) == 0 and int(c.get("idle") or 0) >= self._cfg.sweep_idle_ms:
                await self._client.xgroup_delconsumer(
                    self._cfg.candidates_stream, self._cfg.group, name
                )
                removed += 1
        if removed:
            log.info("swept %d dead consumer(s) from group %s", removed, self._cfg.group)

    async def _maintenance(self) -> list[Candidate]:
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

    async def read(self) -> list[Candidate]:
        assert self._client is not None
        out: list[Candidate] = await self._maintenance()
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
