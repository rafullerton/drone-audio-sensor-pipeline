"""AST voice-filter pipeline: the gate ahead of AE + the archiver.

Consumer-group reader of the pre-filter ingress stream (one or more replicas).
Per burst:
  1. decode the audio (codec-aware; tolerant of phone FLAC)
  2. score voice with the AST stage
  3. VOICE  -> XDEL the burst from Redis (audio gone before archive/AE) and
              write an audio-FREE audit record; never forward
     CLEAN  -> XADD the burst unchanged to the fan-out stream the detector /
              archiver / resampler read
  4. XACK + XDEL the source entry — each entry is delivered to exactly one
     consumer in the group, so pruning the ingress stream as we go is safe even
     with multiple replicas.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import redis.asyncio as aioredis

from .audio import decode_burst
from .config import Config
from .cosmos import VoiceStore
from .voice import build_voice

log = logging.getLogger("ast")

# Burst fields that are metadata (everything except the audio) — copied to the
# audit record so a dropped voice burst stays observable WITHOUT its audio.
_AUDIO_FIELD = b"audio"


class AstFilter:
    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._r: aioredis.Redis | None = None
        self._voice = build_voice(cfg)
        self._cosmos = VoiceStore(cfg)
        self._seen = 0
        self._dropped = 0

    async def start(self) -> None:
        rc = self._cfg.redis
        self._r = aioredis.from_url(rc.url, decode_responses=False)
        await self._r.ping()
        try:
            await self._r.xgroup_create(rc.source_stream, rc.group, id="0", mkstream=True)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        await self._cosmos.connect()
        log.info(
            "ast filter up: voice=%s %s -> %s (drop voice >= %.2f) group=%s consumer=%s",
            self._voice.name, rc.source_stream, rc.sink_stream, self._cfg.voice.threshold,
            rc.group, rc.consumer,
        )

    async def _heartbeat(self, fields: dict) -> None:
        """Stamp per-device audio-delivery liveness on EVERY burst (clean or
        voice). This is what the admin Sensors page reads — a sensor delivering
        audio is 'online' regardless of detections or voice-wiping."""
        rc = self._cfg.redis
        dev = fields.get(b"device_id", b"").decode(errors="replace")
        if not dev:
            return
        meta = json.dumps({
            "last_ms": int(time.time() * 1000),
            "site": fields.get(b"site", b"").decode(errors="replace"),
            "origin": fields.get(b"origin", b"device").decode(errors="replace"),
            "sample_rate": fields.get(b"sample_rate", b"").decode(errors="replace"),
        })
        try:
            await self._r.hset(rc.heartbeat_hash, dev, meta)
            await self._r.hincrby(rc.heartbeat_count_hash, dev, 1)
        except Exception as e:  # never break the gate on a heartbeat hiccup
            log.debug("heartbeat failed for %s: %s", dev, e)

    async def run(self, stop: asyncio.Event) -> None:
        rc = self._cfg.redis
        assert self._r is not None
        while not stop.is_set():
            try:
                resp = await self._r.xreadgroup(
                    rc.group, rc.consumer, {rc.source_stream: ">"},
                    count=rc.batch_count, block=rc.block_ms,
                )
            except aioredis.TimeoutError:
                continue
            for _stream, entries in resp or []:
                # Decode + heartbeat the whole batch, then score it in ONE model
                # forward (sublinear), then act per burst.
                items = []
                for msg_id, fields in entries:
                    self._seen += 1
                    await self._heartbeat(fields)
                    try:
                        codec = fields.get(b"codec", b"flac").decode(errors="replace")
                        sr_hint = int(fields[b"sample_rate"]) if fields.get(b"sample_rate") else None
                        pcm, sr = decode_burst(fields.get(_AUDIO_FIELD, b""), codec, sr_hint)
                        items.append((msg_id, fields, pcm, sr))
                    except Exception as e:
                        log.error("burst %s decode failed: %s", msg_id, e)
                        await self._r.xack(rc.source_stream, rc.group, msg_id)
                        await self._r.xdel(rc.source_stream, msg_id)
                if not items:
                    continue
                try:
                    results = self._voice.score_batch([(p, s) for _, _, p, s in items])
                except Exception as e:
                    log.error("batch score failed (%d bursts): %s", len(items), e)
                    results = [None] * len(items)
                for (msg_id, fields, _pcm, _sr), result in zip(items, results):
                    try:
                        await self._act(fields, result)
                    except Exception as e:
                        log.error("burst %s failed: %s", msg_id, e)
                    finally:
                        await self._r.xack(rc.source_stream, rc.group, msg_id)
                        await self._r.xdel(rc.source_stream, msg_id)

    async def _act(self, fields: dict, result) -> None:
        rc = self._cfg.redis
        # Score failure -> fail safe by forwarding (don't silently drop audio).
        if result is not None and result.voice_score >= self._cfg.voice.threshold:
            # Voice: never forward. Record a kind=voice DETECTION in Cosmos +
            # an audio-free audit entry — but NEVER on the `detections` stream,
            # so TAK never sees it. (The source entry is XDEL'd by the caller.)
            self._dropped += 1
            await self._cosmos.write_voice(fields, result.voice_score, self._voice.name)
            audit = {k: v for k, v in fields.items() if k != _AUDIO_FIELD}
            audit[b"voice_score"] = repr(result.voice_score).encode()
            audit[b"reason"] = b"voice"
            await self._r.xadd(
                rc.audit_stream, audit, maxlen=rc.audit_maxlen, approximate=True
            )
            dev = fields.get(b"device_id", b"?").decode(errors="replace")
            log.info(
                "DROP voice dev=%s score=%.3f (%d/%d dropped)",
                dev, result.voice_score, self._dropped, self._seen,
            )
            return

        # Clean: forward the burst unchanged to the fan-out stream.
        await self._r.xadd(
            rc.sink_stream, fields, maxlen=rc.sink_maxlen, approximate=True
        )

    async def close(self) -> None:
        await self._cosmos.close()
        if self._r is not None:
            await self._r.aclose()
            self._r = None
