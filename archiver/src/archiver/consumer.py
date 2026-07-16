"""Redis stream consumer group reader -> Burst objects.

Reads the same ``audio_bursts`` stream the detector reads, but through its own
consumer group so the two never steal each other's messages. Messages are
acked only after their hour bucket is durably written (see main), so an
archiver crash redelivers unflushed bursts rather than losing them.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis

from .packager import Burst

log = logging.getLogger("archiver.consumer")


class StreamConsumer:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None

    @property
    def _segments_key(self) -> str:
        """The pre-vetted segments ring, or "" when the feature is off."""
        return getattr(self._cfg, "segments_stream_key", "") or ""

    @property
    def _bypass_streams(self) -> list[str]:
        """Every ring archived verbatim (no AST voice gate ran on it): the
        segments ring + any EXTRA_STREAMS (audio_bursts_owa, audio_bursts_hold).
        These skip the voice-verdict join — a missing verdict there is EXPECTED,
        not fail-closed (which would strip the whole OCONUS archive to nothing)."""
        extra = list(getattr(self._cfg, "extra_streams", ()) or ())
        return ([self._segments_key] if self._segments_key else []) + extra

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        streams = [self._cfg.stream_key] + self._bypass_streams
        for s in streams:
            try:
                await self._client.xgroup_create(s, self._cfg.group, id="0", mkstream=True)
                log.info("created consumer group %s on %s", self._cfg.group, s)
            except aioredis.ResponseError as e:
                if "BUSYGROUP" not in str(e):
                    raise
        log.info("consumer connected: streams=%s group=%s", streams, self._cfg.group)

    @staticmethod
    def _to_burst(msg_id: bytes | None, fields: dict, bypass_voice: bool = False,
                  src_stream: str = "") -> Burst:
        # is_voice/voice_score are NOT read off the burst here: voice_filter no
        # longer tags the stream (it's a parallel consumer, not an in-line relay).
        # They are filled at flush from the verdict side-channel via the msg_id.
        # The inline fields are still read as a best-effort fallback so a burst
        # left over from the old serial-tagging path is still honored mid-rollout.
        # bypass_voice bursts (from the segments ring) skip that join entirely.
        return Burst(
            device_id=fields[b"device_id"].decode(),
            origin=fields.get(b"origin", b"prod").decode(),
            seq=int(fields[b"seq"]),
            captured_ms=int(fields[b"captured_ms"]),
            sample_rate=int(fields[b"sample_rate"]),
            site=fields.get(b"site", b"").decode(),
            flac=fields[b"audio"],
            codec=fields.get(b"codec", b"flac").decode(errors="replace"),
            msg_id=msg_id,
            is_voice=(not bypass_voice) and fields.get(b"is_voice", b"0") == b"1",
            voice_score=float(fields.get(b"voice_score", b"0") or b"0"),
            bypass_voice=bypass_voice or fields.get(b"bypass_voice", b"0") == b"1",
            src_stream=src_stream,
        )

    async def fetch_voice_verdicts(
        self, msg_ids: list[bytes]
    ) -> dict[bytes, tuple[bool, float]]:
        """Batch-read the voice gate's per-burst verdicts (written by voice_filter
        to ``<verdict_prefix><msg_id>``) for the given audio_bursts entry ids.
        One pipelined MGET. Returns {msg_id: (is_voice, voice_score)} for the keys
        that exist; a missing key (gate down / TTL expired / not yet scored) is
        simply absent and the caller applies its fail-closed rule."""
        assert self._client is not None, "connect() first"
        out: dict[bytes, tuple[bool, float]] = {}
        ids = [m for m in msg_ids if m is not None]
        if not ids:
            return out
        prefix = self._cfg.verdict_prefix.encode()
        vals = await self._client.mget([prefix + m for m in ids])
        for m, v in zip(ids, vals):
            if v is None:
                continue
            try:
                flag, _, score = v.partition(b":")
                out[m] = (flag == b"1", float(score or b"0"))
            except Exception:
                continue
        return out

    async def read(self) -> list[tuple[bytes, Burst]]:
        """Return (message_id, Burst) pairs; empty list on idle timeout. When the
        segments ring is enabled, both streams are read in one XREADGROUP and
        bursts from the segments ring are tagged bypass_voice (and acked to it)."""
        assert self._client is not None, "connect() first"
        bypass = set(self._bypass_streams)
        streams = {self._cfg.stream_key: ">"}
        for b in bypass:
            streams[b] = ">"
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group, self._cfg.consumer, streams,
                count=self._cfg.batch_count, block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            return []
        out: list[tuple[bytes, Burst]] = []
        for stream, entries in resp or []:
            skey = stream.decode() if isinstance(stream, bytes) else stream
            is_bypass = skey in bypass
            for msg_id, fields in entries:
                out.append((msg_id, self._to_burst(
                    msg_id, fields, bypass_voice=is_bypass, src_stream=skey)))
        return out

    async def ack(self, msg_ids: list[bytes], stream_key: str | None = None) -> None:
        """Ack to the ring the ids came from — a bucket's ids all belong to ONE
        stream (the batcher keys on src_stream). Acking to the wrong stream is a
        no-op that leaves the real pending entry unacked (a slow PEL leak), so
        the caller passes the bucket's src_stream; blank/None = the main ring."""
        if msg_ids and self._client is not None:
            key = stream_key or self._cfg.stream_key
            if key:
                await self._client.xack(key, self._cfg.group, *msg_ids)

    async def reclaim_orphans(self, min_idle_ms: int, max_total: int = 1_000_000,
                              stream_key: str | None = None, bypass: bool = False):
        """Drain stuck pending entries — delivered to a (now-dead) consumer in a
        prior run and never acked. With ``>`` reads they're never revisited, so
        the group PEL grew to ~423k and pinned that much Redis metadata.

        Redis 6.0 has no XAUTOCLAIM and does NOT auto-purge PEL refs to trimmed
        entries, so we do it explicitly: XPENDING (idle > threshold) -> XCLAIM the
        ones that still exist (return them to be archived/dropped) and XACK the
        ones that were trimmed away (clear the dangling ref). Returns
        ``(claimed_bursts, scanned)``. ``stream_key`` selects the ring (defaults to
        the main burst stream); ``bypass`` tags reclaimed bursts as segment audio.
        """
        assert self._client is not None, "connect() first"
        sk = stream_key or self._cfg.stream_key
        out: list[tuple[bytes, Burst]] = []
        scanned = 0
        while scanned < max_total:
            # Redis 6.0 has no XPENDING ... IDLE filter — fetch oldest-first and
            # filter on time_since_delivered client-side. XCLAIM's min-idle IS
            # supported in 6.0, so it still protects genuinely in-flight entries.
            pend = await self._client.xpending_range(
                sk, self._cfg.group, min="-", max="+", count=1000)
            if not pend:
                break
            old = [p for p in pend if int(p.get("time_since_delivered", 0)) >= min_idle_ms]
            if not old:
                break  # remaining pending are live/recent — leave them to the normal path
            ids = [p["message_id"] for p in old]
            scanned += len(ids)
            claimed = await self._client.xclaim(
                sk, self._cfg.group, self._cfg.consumer, min_idle_ms, ids)
            existing = set()
            for msg_id, fields in claimed:
                # XCLAIM returns (None, None) for entries already trimmed from the
                # stream — those are the orphans; we clear them by their original
                # id below. Only real entries have data to archive.
                if msg_id is None or fields is None:
                    continue
                existing.add(msg_id)
                try:
                    out.append((msg_id, self._to_burst(
                        msg_id, fields, bypass_voice=bypass, src_stream=sk)))
                except Exception:  # malformed entry — clear it
                    await self._client.xack(sk, self._cfg.group, msg_id)
            trimmed = [i for i in ids if i not in existing]
            if trimmed:  # dangling refs to trimmed entries — purge from PEL by original id
                await self._client.xack(sk, self._cfg.group, *trimmed)
            if len(old) < len(pend):
                break  # reached the live boundary (older orphans all handled)
        return out, scanned

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
