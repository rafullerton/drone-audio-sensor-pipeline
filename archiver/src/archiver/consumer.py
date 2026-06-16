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

    async def connect(self) -> None:
        self._client = aioredis.from_url(self._cfg.url, decode_responses=False)
        await self._client.ping()
        try:
            await self._client.xgroup_create(
                self._cfg.stream_key, self._cfg.group, id="0", mkstream=True
            )
            log.info("created consumer group %s", self._cfg.group)
        except aioredis.ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        log.info(
            "consumer connected: stream=%s group=%s", self._cfg.stream_key, self._cfg.group
        )

    @staticmethod
    def _to_burst(msg_id: bytes | None, fields: dict) -> Burst:
        # is_voice/voice_score are NOT read off the burst here: voice_filter no
        # longer tags the stream (it's a parallel consumer, not an in-line relay).
        # They are filled at flush from the verdict side-channel via the msg_id.
        # The inline fields are still read as a best-effort fallback so a burst
        # left over from the old serial-tagging path is still honored mid-rollout.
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
            is_voice=fields.get(b"is_voice", b"0") == b"1",
            voice_score=float(fields.get(b"voice_score", b"0") or b"0"),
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
        """Return (message_id, Burst) pairs; empty list on idle timeout."""
        assert self._client is not None, "connect() first"
        try:
            resp = await self._client.xreadgroup(
                self._cfg.group,
                self._cfg.consumer,
                {self._cfg.stream_key: ">"},
                count=self._cfg.batch_count,
                block=self._cfg.block_ms,
            )
        except aioredis.TimeoutError:
            # Blocking read hit the socket timeout with no new messages — idle.
            return []
        out: list[tuple[bytes, Burst]] = []
        for _stream, entries in resp or []:
            for msg_id, fields in entries:
                out.append((msg_id, self._to_burst(msg_id, fields)))
        return out

    async def ack(self, msg_ids: list[bytes]) -> None:
        if msg_ids and self._client is not None:
            await self._client.xack(self._cfg.stream_key, self._cfg.group, *msg_ids)

    async def reclaim_orphans(self, min_idle_ms: int, max_total: int = 1_000_000):
        """Drain stuck pending entries — delivered to a (now-dead) consumer in a
        prior run and never acked. With ``>`` reads they're never revisited, so
        the group PEL grew to ~423k and pinned that much Redis metadata.

        Redis 6.0 has no XAUTOCLAIM and does NOT auto-purge PEL refs to trimmed
        entries, so we do it explicitly: XPENDING (idle > threshold) -> XCLAIM the
        ones that still exist (return them to be archived/dropped) and XACK the
        ones that were trimmed away (clear the dangling ref). Returns
        ``(claimed_bursts, scanned)``.
        """
        assert self._client is not None, "connect() first"
        out: list[tuple[bytes, Burst]] = []
        scanned = 0
        while scanned < max_total:
            # Redis 6.0 has no XPENDING ... IDLE filter — fetch oldest-first and
            # filter on time_since_delivered client-side. XCLAIM's min-idle IS
            # supported in 6.0, so it still protects genuinely in-flight entries.
            pend = await self._client.xpending_range(
                self._cfg.stream_key, self._cfg.group, min="-", max="+", count=1000)
            if not pend:
                break
            old = [p for p in pend if int(p.get("time_since_delivered", 0)) >= min_idle_ms]
            if not old:
                break  # remaining pending are live/recent — leave them to the normal path
            ids = [p["message_id"] for p in old]
            scanned += len(ids)
            claimed = await self._client.xclaim(
                self._cfg.stream_key, self._cfg.group, self._cfg.consumer, min_idle_ms, ids)
            existing = set()
            for msg_id, fields in claimed:
                # XCLAIM returns (None, None) for entries already trimmed from the
                # stream — those are the orphans; we clear them by their original
                # id below. Only real entries have data to archive.
                if msg_id is None or fields is None:
                    continue
                existing.add(msg_id)
                try:
                    out.append((msg_id, self._to_burst(msg_id, fields)))
                except Exception:  # malformed entry — clear it
                    await self._client.xack(self._cfg.stream_key, self._cfg.group, msg_id)
            trimmed = [i for i in ids if i not in existing]
            if trimmed:  # dangling refs to trimmed entries — purge from PEL by original id
                await self._client.xack(self._cfg.stream_key, self._cfg.group, *trimmed)
            if len(old) < len(pend):
                break  # reached the live boundary (older orphans all handled)
        return out, scanned

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
