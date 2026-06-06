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

log = logging.getLogger("review.live")


def _b(fields: dict, key: bytes, default: bytes = b"") -> bytes:
    return fields.get(key, default)


async def tap_bursts(cfg, device_id: str | None, site: str | None):
    """Async-generate (meta, audio_bytes) for live bursts on cfg.live_stream,
    optionally filtered by device_id / site. Raw bytes (decode_responses=False).

    Yields ``(meta: dict, audio: bytes)`` where meta carries seq, sample_rate,
    codec and captured_ms so the client can label the spectrogram tail.
    """
    client = aioredis.from_url(cfg.redis_url, decode_responses=False)
    try:
        await client.ping()
        last_id = "$"  # only bursts added after we begin — a pure tail tap
        while True:
            resp = await client.xread(
                {cfg.live_stream: last_id}, count=cfg.live_count, block=cfg.live_block_ms
            )
            if not resp:
                yield None, b""  # idle tick — lets the WS loop check for disconnect
                continue
            for _stream, entries in resp:
                for entry_id, fields in entries:
                    last_id = entry_id
                    if device_id and _b(fields, b"device_id").decode("utf-8", "ignore") != device_id:
                        continue
                    if site and _b(fields, b"site").decode("utf-8", "ignore") != site:
                        continue
                    audio = _b(fields, b"audio")
                    if not audio:
                        continue
                    meta = {
                        "type": "burst",
                        "seq": int(_b(fields, b"seq", b"0") or 0),
                        "sample_rate": int(_b(fields, b"sample_rate", b"0") or 0),
                        "codec": _b(fields, b"codec", b"flac").decode("utf-8", "ignore"),
                        "captured_ms": int(_b(fields, b"captured_ms", b"0") or 0),
                        "device_id": _b(fields, b"device_id").decode("utf-8", "ignore"),
                        "site": _b(fields, b"site").decode("utf-8", "ignore"),
                        "bytes": len(audio),
                    }
                    yield meta, audio
    finally:
        await client.aclose()
