"""Publishes AE candidates to the candidates stream for the GANON validator.

A candidate carries the AE evidence AND the native audio (FLAC), so the
validator can re-analyze the original signal rather than trust AE. Volume is
low — only bursts that pass the AE gate land here.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis

log = logging.getLogger("detector.candidates")


class CandidatePublisher:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._meta = cfg
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        log.info("candidate publisher -> %s", self._cfg.candidates_stream)

    async def publish(
        self,
        *,
        detection_id: str,
        burst,
        drone_score: float,
        avg: float,
        peak: float,
        seconds_over: float,
        over_count: int,
    ) -> bytes:
        assert self._client is not None
        fields = {
            b"detection_id": detection_id.encode(),
            b"device_id": burst.device_id.encode(),
            b"origin": burst.origin.encode(),
            b"seq": str(burst.seq).encode(),
            b"captured_ms": str(burst.captured_ms).encode(),
            b"received_ms": str(burst.received_ms).encode(),
            b"sample_rate": str(burst.sample_rate).encode(),
            b"duration_ms": str(burst.duration_ms).encode(),
            b"site": burst.site.encode(),
            b"lat": burst.lat.encode(),
            b"lon": burst.lon.encode(),
            b"model_name": self._meta.model_name.encode(),
            b"model_version": self._meta.model_version.encode(),
            b"ae_drone_score": repr(drone_score).encode(),
            b"ae_avg": repr(avg).encode(),
            b"ae_peak": repr(peak).encode(),
            b"ae_seconds_over": repr(seconds_over).encode(),
            b"ae_over_count": str(over_count).encode(),
            b"audio": burst.flac,
        }
        return await self._client.xadd(
            self._cfg.candidates_stream, fields,
            maxlen=self._cfg.candidates_maxlen, approximate=True,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
