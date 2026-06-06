"""Redis stream consumer — reads bursts off the source stream (16k preferred,
8k fallback) and decodes the FLAC to int16 PCM for scoring."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass

import numpy as np
import redis.asyncio as aioredis
import soundfile as sf

log = logging.getLogger("detector.consumer")


@dataclass
class Burst:
    msg_id: bytes
    device_id: str
    origin: str
    seq: int
    captured_ms: int
    sample_rate: int
    duration_ms: int
    site: str
    lat: str
    lon: str
    codec: str
    flac: bytes
    pcm16: np.ndarray


class StreamConsumer:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None
        self._stream: str = self._cfg.source_stream

    @property
    def stream(self) -> str:
        return self._stream

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        # AE prefers 16k: use source_stream if it exists, else the 8k fallback.
        if not await self._client.exists(self._cfg.source_stream) and await self._client.exists(
            self._cfg.fallback_stream
        ):
            self._stream = self._cfg.fallback_stream
            log.info("16k stream absent; consuming 8k fallback %s", self._stream)
        try:
            await self._client.xgroup_create(self._stream, self._cfg.group, id="0", mkstream=True)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        log.info("detector consuming %s (group=%s)", self._stream, self._cfg.group)

    async def read(self) -> list[Burst]:
        assert self._client is not None
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group, self._cfg.consumer, {self._stream: ">"},
                count=self._cfg.batch_count, block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            return []
        out: list[Burst] = []
        for _stream, entries in resp or []:
            for msg_id, f in entries:
                try:
                    out.append(self._to_burst(msg_id, f))
                except Exception as e:  # malformed entry — ack-skip it
                    log.warning("bad burst %s: %s", msg_id, e)
                    await self.ack([msg_id])
        return out

    @staticmethod
    def _to_burst(msg_id: bytes, f: dict) -> Burst:
        flac = f[b"audio"]
        pcm, sr = sf.read(io.BytesIO(flac), dtype="int16", always_2d=False)
        return Burst(
            msg_id=msg_id,
            device_id=f[b"device_id"].decode(),
            origin=f.get(b"origin", b"device").decode(),
            seq=int(f[b"seq"]),
            captured_ms=int(f[b"captured_ms"]),
            sample_rate=int(f.get(b"sample_rate", str(sr).encode())),
            duration_ms=int(f.get(b"duration_ms", b"5000")),
            site=f.get(b"site", b"").decode(),
            lat=f.get(b"lat", b"").decode(),
            lon=f.get(b"lon", b"").decode(),
            codec=f.get(b"codec", b"flac").decode(),
            flac=flac,
            pcm16=pcm,
        )

    async def ack(self, msg_ids: list[bytes]) -> None:
        if msg_ids and self._client is not None:
            await self._client.xack(self._stream, self._cfg.group, *msg_ids)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
