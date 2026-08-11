"""Redis stream consumer group reader -> Burst objects.

Reads the same ``audio_bursts`` stream the detector reads, but through its own
consumer group so the two never steal each other's messages. Messages are
acked only after their audio is durable: after a pre-ACK Blob outbox write in
normal operation, or after the hourly commit when legacy outbox mode is off.
"""

from __future__ import annotations

import logging
import re

import redis.asyncio as aioredis

from .packager import Burst

log = logging.getLogger("archiver.consumer")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _text_field(fields: dict, key: bytes) -> str:
    value = fields.get(key, b"")
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value or "")


def _source_id_field(fields: dict) -> str:
    value = _text_field(fields, b"source_id")
    # Existing stream semantic identities are case-insensitive SHA-256 values;
    # Blob generation identities contain case-sensitive names/ETags and must be
    # preserved exactly for operational reconciliation.
    return value.lower() if _SHA256_RE.fullmatch(value) else value


def _optional_int_field(fields: dict, key: bytes) -> int | None:
    value = fields.get(key)
    if value in (None, b"", ""):
        return None
    return int(value)


class StreamConsumer:
    def __init__(self, cfg) -> None:
        self._cfg = cfg.redis
        self._client: aioredis.Redis | None = None

    @property
    def _segments_key(self) -> str:
        """The pre-vetted segments ring, or "" when the feature is off."""
        return getattr(self._cfg, "segments_stream_key", "") or ""

    @property
    def _main_bypass_voice(self) -> bool:
        """Whether the configured main ring is already vetted/verbatim audio."""
        return bool(getattr(self._cfg, "main_bypass_voice", False))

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
        log.info("consumer connected: streams=%s group=%s consumer=%s",
                 streams, self._cfg.group, self._cfg.consumer)

    # --- advisory cross-replica window ownership -------------------------------
    # Two replicas can legitimately hold bursts for the same device-window (the
    # stream round-robins by message, not by device). Both publishing is SAFE --
    # the blob hour-lease serialises them and the merge de-duplicates -- but it
    # doubles the encode cost and queues on that lease. A short Redis claim lets
    # the loser skip instead, so the work happens once. Best-effort by design: if
    # Redis is unreachable the caller proceeds and the blob lease still holds.

    async def claim_window(self, key: str, ttl_seconds: int) -> bool:
        """Try to become the archiving replica for ``key``. True if we own it."""
        if self._client is None:
            return True
        try:
            got = await self._client.set(
                f"arch:win:{key}", self._cfg.consumer.encode(),
                nx=True, ex=max(1, int(ttl_seconds)))
        except Exception:
            return True  # never let a Redis hiccup stop archiving
        return bool(got)

    async def release_window(self, key: str) -> None:
        """Drop our claim, but only if it is still ours (never free someone else's)."""
        if self._client is None:
            return
        name = f"arch:win:{key}"
        try:
            current = await self._client.get(name)
            if current is not None and current.decode() == self._cfg.consumer:
                await self._client.delete(name)
        except Exception:
            pass  # the TTL is the backstop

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
            source_id=_source_id_field(fields),
            interval_key=_text_field(fields, b"interval_key").lower(),
            pcm_sha256=_text_field(fields, b"pcm_sha256").lower(),
            burst_id=_text_field(fields, b"burst_id").lower(),
            epoch_start_sample=_optional_int_field(fields, b"epoch_start_sample"),
            timebase_hz=_optional_int_field(fields, b"timebase_hz"),
            archive_mode=_text_field(fields, b"archive_mode"),
            source_blob=_text_field(fields, b"source_blob"),
            source_alias=_text_field(fields, b"source_alias"),
            source_sha256=_text_field(fields, b"source_sha256").lower(),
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

    async def record_durability_receipt(
        self, source_id: str, burst_id: str, *, prefix: str, ttl_seconds: int,
    ) -> None:
        """Atomically add one durable burst proof and refresh its source TTL."""
        assert self._client is not None, "connect() first"
        if ttl_seconds <= 0:
            raise ValueError("durability receipt TTL must be positive")
        pipe = self._client.pipeline(transaction=True)
        pipe.sadd(f"{prefix}{source_id}", burst_id)
        pipe.expire(f"{prefix}{source_id}", int(ttl_seconds))
        result = await pipe.execute()
        if len(result) != 2 or not result[1]:
            raise RuntimeError("durability receipt TTL refresh failed")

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
            is_bypass = skey in bypass or (
                skey == self._cfg.stream_key and self._main_bypass_voice
            )
            for msg_id, fields in entries:
                out.append((msg_id, self._to_burst(
                    msg_id, fields, bypass_voice=is_bypass, src_stream=skey)))
        return out

    ARCHIVED_SOURCES_KEY = "gov:archived_sources"

    async def signal_archived_sources(self, names: list[str]) -> None:
        """Publish landing paths whose audio is now durably archived.

        The archiver holds no credentials for the landing container, so it names
        the zips and gov_receiver (which owns that container) deletes them. A
        plain list is enough: the consumer is idempotent because deleting an
        already-deleted blob is a no-op, and an entry lost to a Redis eviction
        only means the zip waits for the reaper instead.
        """
        if not names or self._client is None:
            return
        await self._client.rpush(
            self.ARCHIVED_SOURCES_KEY, *[n.encode() for n in names]
        )

    async def ack(self, msg_ids: list[bytes], stream_key: str | None = None) -> None:
        """Ack to the ring the ids came from — a bucket's ids all belong to ONE
        stream (the batcher keys on src_stream). Acking to the wrong stream is a
        no-op that leaves the real pending entry unacked (a slow PEL leak), so
        the caller passes the bucket's src_stream; blank/None = the main ring."""
        if msg_ids and self._client is not None:
            key = stream_key or self._cfg.stream_key
            if key:
                await self._client.xack(key, self._cfg.group, *msg_ids)

    async def reclaim_orphans(
        self,
        min_idle_ms: int,
        max_total: int = 1_000_000,
        stream_key: str | None = None,
        bypass: bool = False,
        *,
        start_cursor: bytes | str = "-",
        return_cursor: bool = False,
    ):
        """Drain stuck pending entries — delivered to a (now-dead) consumer in a
        prior run and never acked. With ``>`` reads they're never revisited, so
        the group PEL grew to ~423k and pinned that much Redis metadata.

        Redis 6.0 has no XAUTOCLAIM and can retain PEL refs to entries trimmed from
        the ring. XPENDING (idle > threshold) -> XCLAIM returns entries that still
        exist for archival, and reports missing ids separately. Missing ids MUST NOT
        be ACKed here: the caller first proves that a durable outbox copy exists.

        Returns ``(claimed_bursts, scanned, trimmed_ids)``. With
        ``return_cursor=True`` it also returns ``(next_cursor, exhausted)`` so a
        bounded caller can advance past unresolved trimmed tombstones instead of
        rescanning the oldest PEL page forever. ``stream_key`` selects the ring
        (defaults to the main burst stream); ``bypass`` tags reclaimed bursts as
        segment audio.
        """
        assert self._client is not None, "connect() first"
        sk = stream_key or self._cfg.stream_key
        out: list[tuple[bytes, Burst]] = []
        trimmed_ids: list[bytes] = []
        scanned = 0
        examined = 0
        cursor: bytes | str = start_cursor
        exhausted = False
        while examined < max_total:
            # Redis 6.0 has no XPENDING ... IDLE filter — fetch oldest-first and
            # filter on time_since_delivered client-side. XCLAIM's min-idle IS
            # supported in 6.0, so it still protects genuinely in-flight entries.
            page_size = min(1000, max_total - examined)
            # XPENDING's lower bound is inclusive. On later pages request one
            # extra row and discard the cursor itself. This works on Redis 6.0
            # without relying on exclusive-range syntax and, critically, lets us
            # paginate past unresolved trimmed tombstones that remain in the PEL.
            request_count = page_size if cursor == "-" else min(1001, page_size + 1)
            raw = await self._client.xpending_range(
                sk, self._cfg.group, min=cursor, max="+", count=request_count)
            pend = raw
            if cursor != "-":
                pend = [p for p in raw if p["message_id"] != cursor]
            pend = pend[:page_size]
            if not pend:
                exhausted = True
                break
            examined += len(pend)
            cursor = pend[-1]["message_id"]
            old = [p for p in pend if int(p.get("time_since_delivered", 0)) >= min_idle_ms]
            if old:
                ids = [p["message_id"] for p in old]
                scanned += len(ids)
                claimed = await self._client.xclaim(
                    sk, self._cfg.group, self._cfg.consumer, min_idle_ms, ids)
                existing = set()
                for msg_id, fields in claimed:
                    # XCLAIM may omit entries already trimmed from the stream (or
                    # represent them as an empty pair). Only entries with fields can
                    # be reconstructed and handed back to the archiver.
                    if msg_id is None or not fields:
                        continue
                    existing.add(msg_id)
                    try:
                        out.append((msg_id, self._to_burst(
                            msg_id, fields, bypass_voice=bypass, src_stream=sk)))
                    except Exception:  # malformed entry — clear it
                        await self._client.xack(sk, self._cfg.group, msg_id)
                trimmed_ids.extend(i for i in ids if i not in existing)
            if len(raw) < request_count:
                exhausted = True
                break
        if return_cursor:
            return out, scanned, trimmed_ids, ("-" if exhausted else cursor), exhausted
        return out, scanned, trimmed_ids

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
