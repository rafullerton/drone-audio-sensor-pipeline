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
from .loudness import dbfs
from .models.angels_envy import build_primary

log = logging.getLogger("detector")


class Detector:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._consumer = StreamConsumer(cfg)
        self._gate = Gate(cfg)
        # Output stage by publish_mode: quad publishes candidates for GANON;
        # the OWA/Thrifty deployment (DETECTOR_PUBLISH=detections) publishes
        # confirmed detections DIRECTLY (no validator stage).
        if cfg.redis.publish_mode == "detections":
            from .detection_publisher import DirectDetectionPublisher
            self._candidates = DirectDetectionPublisher(cfg)
        else:
            self._candidates = CandidatePublisher(cfg)
        # Quad = Angels Envy (or Kilo); OWA deployment sets PRIMARY_MODEL=thrifty +
        # SOURCE_STREAM=audio_bursts_owa. Site→ring routing is at ingest, not here.
        self._primary = build_primary(cfg)
        self._fired = 0
        self._floored = 0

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

    async def _handle_batch(self, bursts, scores) -> None:
        """Gate the whole read with PIPELINED Redis: one round-trip for all the
        suppression checks, one for all the score appends — instead of one EXISTS
        + one append per burst. Cuts the per-burst round-trip flood ~5-10x (that
        flood, not bandwidth, is what pinned the C1 Redis). Publish/mark-suppressed
        stay per-fire (rare). Intra-read same-device suppression is best-effort
        (checked once per read) — acceptable; the validator + next-read window
        dedupe the rare double-fire."""
        scored = [(b, sc) for b, sc in zip(bursts, scores) if sc is not None]
        if not scored:
            return
        suppressed = await self._gate.is_suppressed_batch(
            list({b.device_id for b, _ in scored}))
        active = [(b, sc) for b, sc in scored if b.device_id not in suppressed]
        if not active:
            return
        buffers = await self._gate.append_batch([
            {"device_id": b.device_id, "seq": b.seq, "ts_ms": b.captured_ms,
             "drone_score": sc.drone_score, "frame_s": b.duration_ms / 1000.0}
            for b, sc in active
        ])
        for (b, sc), buf in zip(active, buffers):
            should_fire, seconds_over, avg, peak, over = self._gate.evaluate(buf)
            if not should_fire:
                continue
            detection_id = uuid.uuid4().hex
            await self._candidates.publish(
                detection_id=detection_id, burst=b, drone_score=sc.drone_score,
                avg=avg, peak=peak, seconds_over=seconds_over, over_count=over)
            await self._gate.mark_suppressed(b.device_id, detection_id)
            self._fired += 1
            log.debug(
                "candidate %s dev=%s seq=%d ae=%.3f peak=%.3f sec_over=%.1f (total %d)",
                detection_id[:8], b.device_id, b.seq, sc.drone_score, peak,
                seconds_over, self._fired)

    async def run(self, stop: asyncio.Event) -> None:
        floor = self._cfg.gate.rms_floor_dbfs
        while not stop.is_set():
            bursts = await self._consumer.read()
            if not bursts:
                continue
            # Loudness floor BEFORE the expensive model: a burst below the floor
            # is near-silence (no real acoustic event) where AE/GANON hallucinate
            # a drone in the noise floor. Skip scoring AND gating for those — they
            # are still acked, but never become candidates. Saves the YAMNet pass
            # too. scores stays aligned to bursts (None == floored/failed, which
            # _handle_batch already skips).
            scores = [None] * len(bursts)
            # Rate gate: this detector only scores bursts at >= min_sample_rate.
            # The 16 kHz (Specter) branch sets 16000 so 8 kHz Shaw/QST bursts that
            # share `audio_bursts` are skipped here (never become 16 kHz candidates);
            # they're still acked and handled by the 8 kHz branch via audio_bursts_8k.
            min_sr = self._cfg.gate.min_sample_rate
            rate_ok = ([i for i, b in enumerate(bursts) if b.sample_rate >= min_sr]
                       if min_sr > 0 else list(range(len(bursts))))
            if len(rate_ok) < len(bursts):
                log.debug("rate-gate skipped %d/%d bursts < %d Hz",
                          len(bursts) - len(rate_ok), len(bursts), min_sr)
            loud_idx = [i for i in rate_ok if dbfs(bursts[i].pcm16) > floor]
            if loud_idx:
                try:
                    loud_scores = self._primary.score_batch(
                        [(bursts[i].pcm16, bursts[i].sample_rate) for i in loud_idx]
                    )
                    for j, i in enumerate(loud_idx):
                        scores[i] = loud_scores[j]
                except Exception as e:
                    log.error("batch score failed (%d bursts): %s", len(loud_idx), e)
            floored = len(bursts) - len(loud_idx)
            if floored:
                self._floored += floored
                log.debug("rms-floor skipped %d/%d bursts < %.0f dBFS (total %d)",
                          floored, len(bursts), floor, self._floored)
            try:
                await self._handle_batch(bursts, scores)
            except Exception as e:
                log.error("batch gate failed (%d bursts): %s", len(bursts), e)
            # Ack the whole read in ONE round-trip (was one XACK per burst).
            await self._consumer.ack([b.msg_id for b in bursts])

    async def close(self) -> None:
        await self._consumer.close()
        await self._gate.close()
        await self._candidates.close()
