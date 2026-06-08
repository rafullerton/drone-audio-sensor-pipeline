"""Live spectral streaming — the Redis fan-out tap.

A viewer subscribes over a WebSocket; this tails the live audio stream and
pushes each matching burst's raw FLAC bytes to the browser, which runs the FFT
(client-side spectrogram — the server never computes spectra). QST's
``live_tail_incremental`` shape.

**Critical Redis design:** a viewer is an EPHEMERAL TAP, not a consumer group.
We ``XREAD`` from ``$`` (only bursts that arrive after we start), so a live view
can never steal/ACK bursts away from the ``detector``/``archiver`` consumer
groups. No persistence is touched — audio stays memory-only.
"""

from __future__ import annotations

import logging

import redis.asyncio as aioredis
import redis.exceptions as redis_exc

log = logging.getLogger("review.live")


def _b(fields: dict, key: bytes, default: bytes = b"") -> bytes:
    return fields.get(key, default)


def _frame(fields: dict, *, backfill: bool):
    """Build the (meta, audio) the WS pushes for one burst."""
    audio = _b(fields, b"audio")
    meta = {
        "type": "burst",
        "seq": int(_b(fields, b"seq", b"0") or 0),
        "sample_rate": int(_b(fields, b"sample_rate", b"0") or 0),
        "codec": _b(fields, b"codec", b"flac").decode("utf-8", "ignore"),
        "captured_ms": int(_b(fields, b"captured_ms", b"0") or 0),
        "device_id": _b(fields, b"device_id").decode("utf-8", "ignore"),
        "site": _b(fields, b"site").decode("utf-8", "ignore"),
        "bytes": len(audio),
        "backfill": backfill,
    }
    return meta, audio


async def recent_devices(cfg, limit: int = 400) -> list[dict]:
    """Distinct devices seen recently on the live stream (for the Multi picker).

    A bounded ``XREVRANGE`` over the live stream, deduped by device_id (newest
    wins). Read-only; never joins a consumer group.
    """
    client = aioredis.from_url(cfg.redis_url, decode_responses=False)
    try:
        await client.ping()
        seen: dict[str, dict] = {}
        for _id, fields in await client.xrevrange(cfg.live_stream, count=limit):
            dev = _b(fields, b"device_id").decode("utf-8", "ignore")
            if not dev or dev in seen:
                continue
            seen[dev] = {
                "device_id": dev,
                "site": _b(fields, b"site").decode("utf-8", "ignore"),
                "sample_rate": int(_b(fields, b"sample_rate", b"0") or 0),
                "last_captured_ms": int(_b(fields, b"captured_ms", b"0") or 0),
            }
        return sorted(seen.values(), key=lambda d: d["last_captured_ms"], reverse=True)
    finally:
        await client.aclose()


async def live_coverage(cfg, scan: int = 2000) -> dict:
    """What audio is buffered in Redis right now (the 'Live' availability stage).

    Scans the tail of the live stream, groups by device → buffered burst count +
    captured_ms span. This is the freshest tier — audio that hasn't been archived
    to Blob yet (memory-only, MAXLEN-bounded). Returns one pseudo-tier dict shaped
    like the archive tiers so the page renders it uniformly.
    """
    client = aioredis.from_url(cfg.redis_url, decode_responses=False)
    try:
        await client.ping()
        devices: dict[str, dict] = {}
        blobs = 0
        bytes_ = 0
        for _id, fields in await client.xrevrange(cfg.live_stream, count=scan):
            audio = _b(fields, b"audio")
            if not audio:
                continue
            dev = _b(fields, b"device_id").decode("utf-8", "ignore") or "?"
            cap = int(_b(fields, b"captured_ms", b"0") or 0)
            blobs += 1
            bytes_ += len(audio)
            dv = devices.setdefault(dev, {"hours": 0, "first": cap, "last": cap})
            dv["hours"] += 1  # here "hours" is really buffered-burst count
            if cap:
                dv["first"] = min(dv["first"] or cap, cap)
                dv["last"] = max(dv["last"], cap)
        # stringify the captured-ms span for display
        import datetime
        def _iso(ms):
            if not ms:
                return "—"
            return datetime.datetime.utcfromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%SZ")
        for dv in devices.values():
            dv["first"], dv["last"] = _iso(dv["first"]), _iso(dv["last"])
        return {"blobs": blobs, "bytes": bytes_, "devices": devices}
    finally:
        await client.aclose()


async def window_bursts(cfg, device_id, site, start_ms: int, end_ms: int, max_bursts: int):
    """Recent tier of the time-window audio request: bursts INGESTED in
    [start_ms, end_ms] (wall-clock) for a device. Stream IDs are ingestion-time
    ms, so we range on them directly. Bounded by what the stream retains
    (MAXLEN). Returns a list of (meta, audio_bytes).

    NOTE: this is ingestion/wall-clock time — "what arrived in this window" —
    which is the scrub-back semantic for live monitoring. Capture-time/historical
    windows (a replayed sensor's original timestamps) are the Blob-archive tier,
    where the manifest's captured_ms is authoritative. Redis bursts also carry
    captured_ms in their meta, so the client can still see original capture time.
    """
    client = aioredis.from_url(cfg.redis_url, decode_responses=False)
    try:
        await client.ping()
        # Bare-ms bounds: Redis reads min as start-0 and max as end-<maxseq>.
        out = []
        entries = await client.xrange(
            cfg.live_stream, min=str(max(0, start_ms)), max=str(end_ms), count=max_bursts * 4
        )
        for _id, fields in entries:
            if device_id and _b(fields, b"device_id").decode("utf-8", "ignore") != device_id:
                continue
            if site and _b(fields, b"site").decode("utf-8", "ignore") != site:
                continue
            if not _b(fields, b"audio"):
                continue
            meta, audio = _frame(fields, backfill=False)
            out.append((meta, audio))
            if len(out) >= max_bursts:
                break
        return out
    finally:
        await client.aclose()


async def tap_bursts(cfg, device_id: str | None, site: str | None):
    """Async-generate (meta, audio_bytes) for live bursts on cfg.live_stream,
    optionally filtered by device_id / site. Raw bytes (decode_responses=False).

    Yields ``(meta: dict, audio: bytes)`` where meta carries seq, sample_rate,
    codec and captured_ms so the client can label the spectrogram tail.
    """
    client = aioredis.from_url(cfg.redis_url, decode_responses=False)
    def _match(fields) -> bool:
        if device_id and _b(fields, b"device_id").decode("utf-8", "ignore") != device_id:
            return False
        if site and _b(fields, b"site").decode("utf-8", "ignore") != site:
            return False
        return _b(fields, b"audio") != b""

    try:
        await client.ping()
        last_id = "$"  # default: pure tail tap (only bursts added after we begin)

        # --- backfill: replay the most-recent buffered bursts so the view is
        # populated immediately (arrival-driven, never a blank wait — and it
        # masks scale-to-zero cold starts). Bounded by what Redis retains. ---
        if cfg.live_backfill_count > 0:
            recent = await client.xrevrange(cfg.live_stream, count=cfg.live_backfill_scan)
            if recent:
                last_id = recent[0][0]  # resume live from the true stream tail (no dup/gap)
                picked = []
                for entry_id, fields in recent:  # newest-first
                    if _match(fields):
                        picked.append((entry_id, fields))
                        if len(picked) >= cfg.live_backfill_count:
                            break
                for entry_id, fields in reversed(picked):  # push oldest-first
                    meta, audio = _frame(fields, backfill=True)
                    yield meta, audio

        # --- live tail ---
        while True:
            try:
                resp = await client.xread(
                    {cfg.live_stream: last_id}, count=cfg.live_count, block=cfg.live_block_ms
                )
            except (redis_exc.TimeoutError, redis_exc.ConnectionError):
                # Azure Redis idles/closes a blocked read when the (filtered)
                # device is quiet. Don't crash the tap — tick and retry; redis-py
                # reconnects on the next command. THIS is what kept sporadic
                # phones from streaming.
                yield None, b""
                continue
            if not resp:
                yield None, b""  # idle tick — lets the WS loop check for disconnect
                continue
            for _stream, entries in resp:
                for entry_id, fields in entries:
                    last_id = entry_id
                    if not _match(fields):
                        continue
                    meta, audio = _frame(fields, backfill=False)
                    yield meta, audio
    finally:
        await client.aclose()
