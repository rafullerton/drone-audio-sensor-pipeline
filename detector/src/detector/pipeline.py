"""Detector pipeline: consume -> AE score -> gate -> publish candidate.

Loop per burst:
  1. skip if the device is in its post-fire suppression window
  2. score with Angels Envy (clean head)
  3. append to the device's score buffer; evaluate the seconds-over gate
  4. on fire: publish a candidate (audio + evidence) and open the suppression
     window
  5. ack the source message

The validator is NOT called here — candidates flow to the validator service.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from .candidate_publisher import CandidatePublisher
from .config import Config
from .consumer import StreamConsumer
from .gate import Gate
from .models.angels_envy import build_primary

log = logging.getLogger("detector")


class Detector:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._consumer = StreamConsumer(cfg)
        self._gate = Gate(cfg)
        self._candidates = CandidatePublisher(cfg)
        self._primary = build_primary(cfg)
        self._fired = 0

    async def start(self) -> None:
        await self._consumer.connect()
        await self._gate.connect(self._cfg.redis.url)
        await self._candidates.connect()
        log.info("detector up: primary=%s stream=%s", self._primary.name, self._consumer.stream)

    async def _handle(self, burst, score) -> None:
        if await self._gate.is_suppressed(burst.device_id):
            return
        frame_s = burst.duration_ms / 1000.0
        buffer = await self._gate.append(
            burst.device_id, seq=burst.seq, ts_ms=burst.captured_ms,
            drone_score=score.drone_score, frame_s=frame_s,
        )
        should_fire, seconds_over, avg, peak, over = self._gate.evaluate(buffer)
        if not should_fire:
            return
        detection_id = uuid.uuid4().hex
        await self._candidates.publish(
            detection_id=detection_id, burst=burst,
            drone_score=score.drone_score, avg=avg, peak=peak,
            seconds_over=seconds_over, over_count=over,
        )
        await self._gate.mark_suppressed(burst.device_id, detection_id)
        self._fired += 1
        # Per-candidate is high-volume (one line per fire; AE fires constantly on
        # busy/ambient audio) -> DEBUG. The confirmed/rejected decision is logged
        # once downstream by the validator, and counts ride the qdepth emitter.
        log.debug(
            "candidate %s dev=%s seq=%d ae=%.3f peak=%.3f sec_over=%.1f (total %d)",
            detection_id[:8], burst.device_id, burst.seq, score.drone_score, peak,
            seconds_over, self._fired,
        )

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            bursts = await self._consumer.read()
            if not bursts:
                continue
            # ONE batched inference for the whole read, then per-burst gate logic.
            try:
                scores = self._primary.score_batch(
                    [(b.pcm16, b.sample_rate) for b in bursts]
                )
            except Exception as e:
                log.error("batch score failed (%d bursts): %s", len(bursts), e)
                scores = [None] * len(bursts)
            for b, sc in zip(bursts, scores):
                try:
                    if sc is not None:
                        await self._handle(b, sc)
                except Exception as e:
                    log.error("burst %s failed: %s", b.msg_id, e)
                finally:
                    await self._consumer.ack([b.msg_id])

    async def close(self) -> None:
        await self._consumer.close()
        await self._gate.close()
        await self._candidates.close()
