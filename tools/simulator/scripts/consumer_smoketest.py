#!/usr/bin/env python3
"""Detector-side smoke test for the data plane.

Stands in for the (not-yet-built) inference worker: joins the Redis stream
through a consumer group exactly as the detector will, decodes each FLAC burst
in memory, and prints its shape + RMS level. Proves the producer/consumer
contract end to end without any cloud dependency.

    python scripts/consumer_smoketest.py --redis-url redis://localhost:6379 \
        --stream audio_bursts --count 5
"""

from __future__ import annotations

import argparse
import asyncio
import sys

import numpy as np
import redis.asyncio as aioredis

sys.path.insert(0, "src")
from dronesim.audio import decode_flac  # noqa: E402


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--redis-url", default="redis://localhost:6379")
    p.add_argument("--stream", default="audio_bursts")
    p.add_argument("--group", default="inference")
    p.add_argument("--consumer", default="smoketest-1")
    p.add_argument("--count", type=int, default=5, help="messages to read then exit")
    p.add_argument("--block-ms", type=int, default=10_000)
    args = p.parse_args()

    r = aioredis.from_url(args.redis_url, decode_responses=False)
    try:
        await r.xgroup_create(args.stream, args.group, id="0", mkstream=True)
    except aioredis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise  # group already exists is fine

    seen = 0
    while seen < args.count:
        resp = await r.xreadgroup(
            args.group, args.consumer, {args.stream: ">"}, count=1, block=args.block_ms
        )
        if not resp:
            print("(no messages — is the simulator running?)")
            continue
        for _stream, entries in resp:
            for msg_id, fields in entries:
                audio, sr = decode_flac(fields[b"audio"])
                rms = float(np.sqrt(np.mean((audio.astype(np.float32) / 32768) ** 2)))
                print(
                    f"{msg_id.decode():>20}  "
                    f"dev={fields[b'device_id'].decode():<16} "
                    f"seq={fields[b'seq'].decode():>4} "
                    f"sr={sr} samples={len(audio):>6} "
                    f"dur={len(audio)/sr:.1f}s rms={rms:.4f} "
                    f"flac={len(fields[b'audio'])}B"
                )
                await r.xack(args.stream, args.group, msg_id)
                seen += 1
    await r.aclose()
    print(f"\nOK — decoded {seen} FLAC bursts from the stream.")


if __name__ == "__main__":
    asyncio.run(main())
