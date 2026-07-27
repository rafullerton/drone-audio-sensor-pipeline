"""Publishes confirmed detections to the detections stream.

Prod target is Azure Service Bus (-> TAK publisher), mirroring the GCP
Pub/Sub path; a Redis stream keeps the pipeline self-contained here. The
detection event is lightweight (no audio) — the confirmed operator alert.
"""

from __future__ import annotations

import json
import logging
import time

import redis.asyncio as aioredis

log = logging.getLogger("validator.publisher")


class DetectionPublisher:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        log.info("detection publisher -> %s", self._cfg.detections_stream)

    async def publish(self, *, candidate_fields: dict, result) -> bytes:
        assert self._client is not None
        # Carry the AE evidence through and add the validator's verdict.
        def g(k: bytes, default: bytes = b"") -> bytes:
            return candidate_fields.get(k, default)

        fields = {
            b"detection_id": g(b"detection_id"),
            b"device_id": g(b"device_id"),
            b"seq": g(b"seq"),
            b"captured_ms": g(b"captured_ms"),
            b"received_ms": g(b"received_ms"),
            b"site": g(b"site"),
            b"lat": g(b"lat"),
            b"lon": g(b"lon"),
            b"model_name": g(b"model_name"),
            b"model_version": g(b"model_version"),
            b"ae_drone_score": g(b"ae_drone_score"),
            b"ae_peak": g(b"ae_peak"),
            b"ae_seconds_over": g(b"ae_seconds_over"),
            b"validator": getattr(result, "validator_name", "kilo").encode(),
            # `validator_correlation` is the validator-agnostic score; `ganon_correlation`
            # is the legacy key kept for back-compat (admin + older records read it).
            b"ganon_correlation": repr(result.correlation).encode(),
            b"validator_correlation": repr(result.correlation).encode(),
            b"ganon_detail": result.detail.encode(),
            b"confirmed": b"1",
            b"confirmed_ms": str(int(time.time() * 1000)).encode(),
        }
        # Structured GANON payload (parity with the Cosmos doc): promoted scalars
        # as their own stream fields + the full blob (incl. the Features map) as a
        # JSON string. Stream values are bytes; extra is empty for Kilo/mock, and
        # tak_publisher only reads what it needs, so these are additive & harmless.
        extra = getattr(result, "extra", None) or {}
        if extra:
            for k in ("prob_tp", "prob_tp_stage1", "prob_tp_stage2", "n_candidates",
                      "platform", "min_freq", "max_freq", "start_seconds", "end_seconds",
                      "window_start_ms"):
                v = extra.get(k)
                if v is not None:
                    fields[f"ganon_{k}".encode()] = str(v).encode()
            try:
                fields[b"ganon_json"] = json.dumps(extra, separators=(",", ":")).encode()
            except Exception:  # noqa: BLE001 — best-effort; never block the alert
                pass
        return await self._client.xadd(
            self._cfg.detections_stream, fields,
            maxlen=self._cfg.detections_maxlen, approximate=True,
        )

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
