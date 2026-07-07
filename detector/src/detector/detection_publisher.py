"""Direct-to-detections publisher — the OWA (Thrifty) pipeline's output stage.

The quad cascade publishes CANDIDATES (audio + evidence) for the GANON
validator to confirm. The OWA pipeline has no second-stage validator — Thrifty's
gate decision IS the detection — so this publishes a confirmed, detections-
schema record straight to the ``detections`` stream (same shape the validator
writes: lightweight, NO audio), where tak_publisher and the admin pick it up
exactly like a quad confirmation.

Selected with ``DETECTOR_PUBLISH=detections`` (default ``candidates`` keeps the
quad behavior). Schema notes: ``ganon_*`` keys are kept for detections-schema
compat (admin/review read them) and carry Thrifty's score;
``validator=thrifty-direct`` marks the no-validator provenance.
"""

from __future__ import annotations

import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("detector")


class DirectDetectionPublisher:
    """Same call contract as CandidatePublisher.publish(); different stream +
    schema. The pipeline picks one or the other by cfg.redis.publish_mode."""

    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._meta = cfg
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        log.info("DIRECT detection publisher -> %s (no validator stage)",
                 self._cfg.detections_stream)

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
            b"validator": b"thrifty-direct",
            b"ganon_correlation": repr(drone_score).encode(),
            b"ganon_detail": b"owa direct (no validator stage)",
            b"confirmed": b"1",
            b"confirmed_ms": str(int(time.time() * 1000)).encode(),
        }
        return await self._client.xadd(
            self._cfg.detections_stream, fields,
            maxlen=self._cfg.detections_maxlen, approximate=True,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
