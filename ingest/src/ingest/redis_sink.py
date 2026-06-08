"""Redis Streams sink.

Writes a burst to the ``audio_bursts`` stream using the SAME field schema the
simulator's data plane produces, so every downstream consumer (resampler,
archiver, detector) works identically whether the burst came from a real phone
(via this service) or the simulator (direct XADD).
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("ingest.redis")


class RedisSink:
    def __init__(self, cfg) -> None:
        self._cfg = cfg
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.redis_url, decode_responses=False)
        await self._client.ping()
        log.info("redis sink connected: stream=%s", self._cfg.stream_key)

    async def ping(self) -> bool:
        if self._client is None:
            return False
        try:
            return bool(await self._client.ping())
        except Exception:
            return False

    async def publish_burst(
        self,
        *,
        device_id: str,
        session_id: str,
        seq: int,
        sample_rate: int,
        codec: str,
        duration_ms: int,
        captured_ms: int,
        latitude: float | None,
        longitude: float | None,
        site_label: str,
        origin: str,
        audio: bytes,
    ) -> bytes:
        assert self._client is not None, "connect() first"
        fields = {
            b"device_id": device_id.encode(),
            b"session_id": session_id.encode(),
            b"seq": str(seq).encode(),
            b"sample_rate": str(sample_rate).encode(),
            b"codec": (codec or "flac").encode(),
            b"duration_ms": str(duration_ms).encode(),
            b"captured_ms": str(captured_ms).encode(),
            # Cloud-receipt timestamp (server clock) — the start of "data-detect"
            # latency. captured_ms is the DEVICE clock; received_ms is ours, so
            # received_ms -> confirmed_ms is skew-free in-cloud processing time.
            b"received_ms": str(int(time.time() * 1000)).encode(),
            b"lat": (repr(latitude) if latitude is not None else "").encode(),
            b"lon": (repr(longitude) if longitude is not None else "").encode(),
            b"site": site_label.encode(),
            b"origin": (origin or "device").encode(),
            b"audio": audio,
        }
        return await self._client.xadd(
            self._cfg.stream_key, fields, maxlen=self._cfg.maxlen, approximate=True
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
