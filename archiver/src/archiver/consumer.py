"""Redis stream consumer group reader -> Burst objects.

Reads the same ``audio_bursts`` stream the detector reads, but through its own
consumer group so the two never steal each other's messages. Messages are
acked only after their hour bucket is durably written (see main), so an
archiver crash redelivers unflushed bursts rather than losing them.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis

from .packager import Burst

log = logging.getLogger("archiver.consumer")


class StreamConsumer:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        try:
            await self._client.xgroup_create(
                self._cfg.stream_key, self._cfg.group, id="0", mkstream=True
            )
            log.info("created consumer group %s", self._cfg.group)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        log.info(
            "consumer connected: stream=%s group=%s", self._cfg.stream_key, self._cfg.group
        )

    @staticmethod
    def _to_burst(fields: dict) -> Burst:
        return Burst(
            device_id=fields[b"device_id"].decode(),
            origin=fields.get(b"origin", b"prod").decode(),
            seq=int(fields[b"seq"]),
            captured_ms=int(fields[b"captured_ms"]),
            sample_rate=int(fields[b"sample_rate"]),
            site=fields.get(b"site", b"").decode(),
            flac=fields[b"audio"],
            codec=fields.get(b"codec", b"flac").decode(errors="replace"),
            is_voice=fields.get(b"is_voice", b"0") == b"1",
            voice_score=float(fields.get(b"voice_score", b"0") or b"0"),
        )

    async def read(self) -> list[tuple[bytes, Burst]]:
        """Return (message_id, Burst) pairs; empty list on idle timeout."""
        assert self._client is not None, "connect() first"
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group,
                self._cfg.consumer,
                {self._cfg.stream_key: ">"},
                count=self._cfg.batch_count,
                block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            # Blocking read hit the socket timeout with no new messages — idle.
            return []
        out: list[tuple[bytes, Burst]] = []
        for _stream, entries in resp or []:
            for msg_id, fields in entries:
                out.append((msg_id, self._to_burst(fields)))
        return out

    async def ack(self, msg_ids: list[bytes]) -> None:
        if msg_ids and self._client is not None:
            await self._client.xack(self._cfg.stream_key, self._cfg.group, *msg_ids)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
