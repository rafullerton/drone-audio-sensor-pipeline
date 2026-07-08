"""AST voice-filter pipeline: a SIDECAR voice scorer on audio_bursts.

Consumer-group reader of ``audio_bursts`` (one or more replicas) — running in
PARALLEL with the detector/resampler/archiver, not in series ahead of them.
Per burst:
  1. decode the audio (codec-aware; tolerant of phone FLAC)
  2. score voice with the Silero/AST stage
  3. write the verdict ("<0|1>:<score>") to ``<verdict_prefix><msg_id>`` (TTL'd),
     keyed by the audio_bursts entry id — the archiver joins it at flush to do
     the actual PII strip. VOICE bursts also get an audio-FREE audit record +
     Cosmos kind=voice (observability only).
  4. XACK the source entry. It does NOT XDEL — audio_bursts is the shared fan-out
     stream (others read it); it is length-trimmed by the producers' MAXLEN. Each
     entry is delivered to exactly one consumer IN THIS GROUP, so per-replica
     distribution is unchanged.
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
            "voice sidecar up: voice=%s reading %s (flag voice >= %.2f) -> verdict %s<id> ttl=%ss group=%s consumer=%s",
            self._voice.name, rc.source_stream, self._cfg.voice.threshold,
            rc.verdict_prefix, rc.verdict_ttl_s, rc.group, rc.consumer,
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
            "lat": fields.get(b"lat", b"").decode(errors="replace"),
            "lon": fields.get(b"lon", b"").decode(errors="replace"),
            "alt": fields.get(b"alt", b"").decode(errors="replace"),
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
        """Voice-score a batch of (msg_id, fields) audio_bursts entries, write each
        verdict to the side-channel, then XACK — but ONLY entries whose verdict we
        DURABLY wrote (ack-after-verdict).

        Invariant: an entry is acked iff its verdict is in Redis for the archiver
        to read. The archiver runs ``VOICE_FAIL_CLOSED`` — a burst with no verdict
        at flush is stripped — so acking without a durable verdict (the previous
        ``xack(*all_ids)``) silently deleted real audio with no recovery path
        (acked => out of this group's PEL => never re-scored). Now:
          - transient failures (whole-batch score error, or a per-burst _act side
            effect throwing) write NO verdict and are NOT acked, so they stay in the
            PEL and the reclaim path retries them;
          - an UNDECODABLE burst (permanent — won't decode on retry, and the
            archiver can't package it either) gets an explicit fail-closed verdict
            so it acks terminally instead of looping forever in reclaim.
        Shared by the live read and the reclaim path (verdict SETEX is idempotent on
        re-process). Never XDEL — audio_bursts is shared and trimmed by producers'
        MAXLEN."""
        rc = self._cfg.redis
        if not entries:
            return
        # Redis is PIPELINED across the whole batch: one round-trip for all
        # heartbeats, one for all verdict writes, one for the ack — not ~4
        # round-trips per burst (the flood that pinned the C1 Redis).
        self._seen += len(entries)
        await self._heartbeat_batch([f for _, f in entries])
        verdicts: list[tuple[bytes, bytes]] = []  # (msg_id, "<0|1>:<score>") — DURABLE before ack
        items = []
        for msg_id, fields in entries:
            try:
                codec = fields.get(b"codec", b"flac").decode(errors="replace")
                sr_hint = int(fields[b"sample_rate"]) if fields.get(b"sample_rate") else None
                pcm, sr = decode_burst(fields.get(_AUDIO_FIELD, b""), codec, sr_hint)
                items.append((msg_id, fields, pcm, sr))
            except Exception as e:
                # Permanent: won't decode on retry, archiver can't package it.
                # Explicit fail-closed verdict (treat as voice -> stripped) so it
                # acks with a durable record instead of acking-without-verdict.
                log.error("burst %s decode failed (fail-closed verdict): %s", msg_id, e)
                verdicts.append((msg_id, b"1:0.0"))
        if items:
            try:
                results = self._voice.score_batch([(p, s) for _, _, p, s in items])
            except Exception as e:
                # Transient (model hiccup): write NO verdict, do NOT ack — leave the
                # whole decoded batch pending so the reclaim path retries it.
                log.error("batch score failed (%d bursts) — leaving unacked for retry: %s",
                          len(items), e)
                results = [None] * len(items)
            for (msg_id, fields, _pcm, _sr), result in zip(items, results):
                if result is None:
                    continue  # transient score failure -> no verdict, not acked, retried
                try:
                    is_voice, score = await self._act(fields, result)
                    # float() guards against a numpy scalar (repr differs in numpy 2.x).
                    verdicts.append((msg_id, f"{1 if is_voice else 0}:{float(score)!r}".encode()))
                except Exception as e:
                    # Transient side-effect failure (cosmos/audit) -> not acked, retried.
                    log.error("act failed for %s — leaving unacked for retry: %s", msg_id, e)
        if not verdicts:
            return  # nothing durably decided this pass; every entry stays pending
        # Write every verdict, THEN ack only those ids. pipe.execute() raises on
        # failure, so we ack nothing and the whole batch is retried via the PEL.
        async with self._r.pipeline(transaction=False) as pipe:
            for msg_id, val in verdicts:
                pipe.set(rc.verdict_prefix.encode() + msg_id, val, ex=rc.verdict_ttl_s)
            await pipe.execute()
        await self._r.xack(rc.source_stream, rc.group, *[m for m, _ in verdicts])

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
            # last_ms = the burst's CAPTURED time, not ingest (now). A bridged
            # source (Shaw) ingests audio whose captured_ms is up to ~minutes old;
            # QST's live edge reads last_ms, so stamping ingest time makes the live
            # cursor outrun the actual audio (blank head + stalled stream). Newest
            # per device wins via last-write in the pipeline below.
            try:
                cms = int(fields.get(b"captured_ms") or now)
            except (TypeError, ValueError):
                cms = now
            # recv_ms = when the burst REACHED us (received_ms, else gate time). This
            # is the DELIVERY-liveness signal the admin Sensors page uses — distinct
            # from last_ms (capture time) so a batch/pull feed whose captured_ms lags
            # hours (gov blob, Shaw pull) still reads "online" when actively sending.
            try:
                rms = int(fields.get(b"received_ms") or now)
            except (TypeError, ValueError):
                rms = now
            meta = json.dumps({
                "last_ms": cms,
                "recv_ms": rms,
                "site": fields.get(b"site", b"").decode(errors="replace"),
                "origin": fields.get(b"origin", b"device").decode(errors="replace"),
                "sample_rate": fields.get(b"sample_rate", b"").decode(errors="replace"),
                "lat": fields.get(b"lat", b"").decode(errors="replace"),
                "lon": fields.get(b"lon", b"").decode(errors="replace"),
                "alt": fields.get(b"alt", b"").decode(errors="replace"),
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

    async def _act(self, fields: dict, result) -> tuple[bool, float]:
        """Score one burst and run the voice side-effects. Returns
        (is_voice, voice_score) for the caller to write to the verdict
        side-channel; the rare voice side-effects (audit + Cosmos) stay inline
        since voice bursts are uncommon.

        TAG, don't strip. The gate never drops audio: it records a verdict for
        EVERY burst, so the drone detector (a parallel consumer of the same
        stream) still scores audio Silero mislabels as voice. The ARCHIVER does
        the actual PII strip — it drops a voice burst from the Hot blob only if NO
        confirmed detection lands within the suppression window. Redis is
        memory-only (never disk), so transit there is fine; the blob is the
        persistent surface, and that's where voice-without-a-detection is removed."""
        rc = self._cfg.redis
        score = result.voice_score if result is not None else 0.0
        # result None (decode/scoring error) -> verdict 0 (keep), matching the old
        # behavior of forwarding an un-tagged burst; the archiver default is keep.
        is_voice = result is not None and score >= self._cfg.voice.threshold
        if is_voice:
            self._dropped += 1  # "flagged" — stays in Redis, maybe stripped at archive
            # Observability only (never on the `detections` stream, so TAK never sees it).
            await self._cosmos.write_voice(fields, score, self._voice.name)
            audit = {k: v for k, v in fields.items() if k != _AUDIO_FIELD}
            audit[b"voice_score"] = repr(score).encode()
            audit[b"reason"] = b"voice"
            await self._r.xadd(
                rc.audit_stream, audit, maxlen=rc.audit_maxlen, approximate=True
            )
            dev = fields.get(b"device_id", b"?").decode(errors="replace")
            log.info(
                "FLAG voice dev=%s score=%.3f (verdict written; strip at archive) (%d/%d)",
                dev, score, self._dropped, self._seen,
            )
        return is_voice, score

    async def close(self) -> None:
        await self._cosmos.close()
        if self._r is not None:
            await self._r.aclose()
            self._r = None
