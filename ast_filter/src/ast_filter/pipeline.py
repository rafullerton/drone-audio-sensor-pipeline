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


def _dec(v) -> str:
    return v.decode() if isinstance(v, bytes) else v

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
        self._last_maintenance = 0.0  # monotonic; 0.0 -> run on first read cycle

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
            # PEL maintenance first: reclaim raw entries orphaned by a crashed/
            # scaled-down replica and sweep dead consumers. ast is a TAGGER that
            # forwards EVERY burst, so reclaimed entries are processed through the
            # IDENTICAL forward path as freshly-read ones (re-score voice + forward
            # + ack+del) — _process_entries handles both. Best-effort: a
            # maintenance error never kills the read loop.
            reclaimed = await self._maintenance()
            if reclaimed:
                await self._process_entries(reclaimed)
            try:
                resp = await self._r.xreadgroup(
                    rc.group, rc.consumer, {rc.source_stream: ">"},
                    count=rc.batch_count, block=rc.block_ms,
                )
            except aioredis.TimeoutError:
                continue
            for _stream, entries in resp or []:
                await self._process_entries(entries)

    async def _process_entries(self, entries: list) -> None:
        """Voice-score + forward + ack+del a batch of raw (msg_id, fields)
        entries. Shared by the live read and the reclaim path so a reclaimed
        burst is handled identically to a freshly-read one."""
        rc = self._cfg.redis
        if not entries:
            return
        # Redis is PIPELINED across the whole batch: one round-trip for all
        # heartbeats, one for all forwards, one for all ack+del — instead of
        # ~5 round-trips per burst (hset+hincrby+xadd+xack+xdel), the flood
        # that pinned the C1 Redis.
        all_ids = [msg_id for msg_id, _ in entries]
        self._seen += len(entries)
        await self._heartbeat_batch([f for _, f in entries])
        items = []
        for msg_id, fields in entries:
            try:
                codec = fields.get(b"codec", b"flac").decode(errors="replace")
                sr_hint = int(fields[b"sample_rate"]) if fields.get(b"sample_rate") else None
                pcm, sr = decode_burst(fields.get(_AUDIO_FIELD, b""), codec, sr_hint)
                items.append((fields, pcm, sr))
            except Exception as e:
                log.error("burst %s decode failed: %s", msg_id, e)
        if items:
            try:
                results = self._voice.score_batch([(p, s) for _, p, s in items])
            except Exception as e:
                log.error("batch score failed (%d bursts): %s", len(items), e)
                results = [None] * len(items)
            forwards = []
            for (fields, _pcm, _sr), result in zip(items, results):
                try:
                    forwards.append(await self._act(fields, result))
                except Exception as e:
                    log.error("act failed: %s", e)
            if forwards:
                async with self._r.pipeline(transaction=False) as pipe:
                    for out in forwards:
                        pipe.xadd(rc.sink_stream, out, maxlen=rc.sink_maxlen, approximate=True)
                    await pipe.execute()
        # Ack + delete the whole batch in one round-trip (good + bad).
        async with self._r.pipeline(transaction=False) as pipe:
            pipe.xack(rc.source_stream, rc.group, *all_ids)
            pipe.xdel(rc.source_stream, *all_ids)
            await pipe.execute()

    async def _reclaim(self) -> list:
        """Claim raw bursts orphaned by a crashed/restarted/scaled-down replica
        (delivered but idle > reclaim_idle_ms) and purge PEL refs to entries the
        stream has already trimmed. Returns (msg_id, fields) tuples shaped like
        xreadgroup entries so the caller re-processes them identically.

        Redis 6.0 (the Azure Gov ceiling) has no XAUTOCLAIM and does NOT
        auto-purge PEL refs to trimmed entries, so this is the explicit
        XPENDING -> XCLAIM dance (same pattern as the validator). XCLAIM's
        min-idle still protects genuinely in-flight entries. Entries whose data
        was trimmed come back as (None, None) — those are XACKed by original id
        to clear the dangling ref."""
        rc = self._cfg.redis
        out: list = []
        scanned = 0
        while scanned < 10_000:
            pend = await self._r.xpending_range(
                rc.source_stream, rc.group, min="-", max="+", count=200
            )
            if not pend:
                break
            old = [p for p in pend if int(p.get("time_since_delivered", 0)) >= rc.reclaim_idle_ms]
            if not old:
                break  # remaining pending are live/recent — leave them to their consumers
            ids = [p["message_id"] for p in old]
            scanned += len(ids)
            claimed = await self._r.xclaim(
                rc.source_stream, rc.group, rc.consumer, rc.reclaim_idle_ms, ids,
            )
            existing = set()
            for msg_id, f in claimed:
                if msg_id is None or f is None:
                    continue  # trimmed from the stream — cleared below
                existing.add(msg_id)
                out.append((msg_id, f))
            dangling = [i for i in ids if i not in existing]
            if dangling:
                await self._r.xack(rc.source_stream, rc.group, *dangling)
            if len(old) < len(pend):
                break  # reached the live boundary — older orphans all handled
        if scanned:
            log.info(
                "reclaim: scanned=%d reprocessing=%d trimmed-purged=%d",
                scanned, len(out), scanned - len(out),
            )
        return out

    async def _sweep_dead_consumers(self) -> None:
        """Delete group consumers left behind by dead replicas. Per-replica
        hostname consumer names (needed for distribution) mean every
        restart/scale-down strands a name in the group forever. Only consumers
        with NO pending entries are removed (the reclaim above empties dead ones
        first), so nothing is dropped."""
        rc = self._cfg.redis
        cons = await self._r.xinfo_consumers(rc.source_stream, rc.group)
        removed = 0
        for c in cons:
            c = {_dec(k): v for k, v in c.items()}
            name = _dec(c.get("name"))
            if name == rc.consumer:
                continue
            if int(c.get("pending") or 0) == 0 and int(c.get("idle") or 0) >= rc.sweep_idle_ms:
                await self._r.xgroup_delconsumer(rc.source_stream, rc.group, name)
                removed += 1
        if removed:
            log.info("swept %d dead consumer(s) from group %s", removed, rc.group)

    async def _maintenance(self) -> list:
        """Reclaim + sweep, on startup then every maintenance_interval_s.
        Best-effort: a maintenance error must never take the read loop down."""
        rc = self._cfg.redis
        now = time.monotonic()
        if self._last_maintenance and now - self._last_maintenance < rc.maintenance_interval_s:
            return []
        self._last_maintenance = now
        try:
            out = await self._reclaim()
            await self._sweep_dead_consumers()
            return out
        except Exception as e:
            log.warning("PEL maintenance failed (continuing): %s", e)
            return []

    async def _heartbeat_batch(self, fields_list: list[dict]) -> None:
        """Stamp audio-delivery liveness for the whole read in ONE round-trip
        (was hset+hincrby per burst). Best-effort — never break the gate."""
        rc = self._cfg.redis
        now = int(time.time() * 1000)
        entries = []
        for fields in fields_list:
            dev = fields.get(b"device_id", b"").decode(errors="replace")
            if not dev:
                continue
            meta = json.dumps({
                "last_ms": now,
                "site": fields.get(b"site", b"").decode(errors="replace"),
                "origin": fields.get(b"origin", b"device").decode(errors="replace"),
                "sample_rate": fields.get(b"sample_rate", b"").decode(errors="replace"),
            })
            entries.append((dev, meta))
        if not entries:
            return
        try:
            async with self._r.pipeline(transaction=False) as pipe:
                for dev, meta in entries:
                    pipe.hset(rc.heartbeat_hash, dev, meta)
                    pipe.hincrby(rc.heartbeat_count_hash, dev, 1)
                await pipe.execute()
        except Exception as e:  # pragma: no cover
            log.debug("heartbeat batch failed: %s", e)

    async def _act(self, fields: dict, result) -> dict:
        """Build the forward record (voice-tagged). Returns it for the caller to
        XADD in a batched pipeline; the rare voice side-effects (audit + Cosmos)
        stay inline since voice bursts are uncommon."""
        rc = self._cfg.redis
        # TAG, don't strip. The gate no longer drops voice: it tags every burst
        # with voice_score/is_voice and forwards ALL of them, so the drone
        # detector still scores audio Silero mislabels as voice. The ARCHIVER does
        # the actual PII strip — it drops a voice burst from the Hot blob only if
        # NO confirmed detection lands within the suppression window. Redis is
        # memory-only (never disk), so transit there is fine; the blob is the
        # persistent surface, and that's where voice-without-a-detection is removed.
        out = dict(fields)
        is_voice = result is not None and result.voice_score >= self._cfg.voice.threshold
        if result is not None:
            out[b"voice_score"] = repr(result.voice_score).encode()
            out[b"is_voice"] = b"1" if is_voice else b"0"
        if is_voice:
            self._dropped += 1  # now "flagged" — kept in Redis, maybe stripped at archive
            # Observability only (never on the `detections` stream, so TAK never sees it).
            await self._cosmos.write_voice(fields, result.voice_score, self._voice.name)
            audit = {k: v for k, v in fields.items() if k != _AUDIO_FIELD}
            audit[b"voice_score"] = repr(result.voice_score).encode()
            audit[b"reason"] = b"voice"
            await self._r.xadd(
                rc.audit_stream, audit, maxlen=rc.audit_maxlen, approximate=True
            )
            dev = fields.get(b"device_id", b"?").decode(errors="replace")
            log.info(
                "FLAG voice dev=%s score=%.3f (forwarded; strip at archive) (%d/%d)",
                dev, result.voice_score, self._dropped, self._seen,
            )

        # Forward ALL bursts (voice-tagged) to the fan-out stream — the caller
        # XADDs these in one pipelined round-trip for the whole read.
        return out

    async def close(self) -> None:
        await self._cosmos.close()
        if self._r is not None:
            await self._r.aclose()
            self._r = None
