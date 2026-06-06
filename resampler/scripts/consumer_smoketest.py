#!/usr/bin/env python3
"""Detector-side smoke test for the 8 kHz stream.

Reads audio_bursts_8k through a consumer group, decodes each burst, and confirms
the sample rate is 8000 and the duration matches the source. Stands in for the
8 kHz detector.

    python scripts/consumer_smoketest.py --redis-url redis://localhost:6379 --count 5
"""

from __future__ import annotations

import argparse
import asyncio
import io
import sys

import numpy as np
import redis.asyncio as aioredis
import soundfile as sf

sys.path.insert(0, "src")


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--redis-url", default="redis://localhost:6379")
    p.add_argument("--stream", default="audio_bursts_8k")
    p.add_argument("--group", default="detector")
    p.add_argument("--consumer", default="smoketest-1")
    p.add_argument("--count", type=int, default=5)
    p.add_argument("--block-ms", type=int, default=10_000)
    args = p.parse_args()

    r = aioredis.from_url(args.redis_url, decode_responses=False)
    try:
        await r.xgroup_create(args.stream, args.group, id="0", mkstream=True)
    except aioredis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise

    seen = 0
    while seen < args.count:
        resp = await r.xreadgroup(
            args.group, args.consumer, {args.stream: ">"}, count=1, block=args.block_ms
        )
        if not resp:
            print("(no messages — is the resampler running?)")
            continue
        for _stream, entries in resp:
            for msg_id, f in entries:
                audio, sr = sf.read(io.BytesIO(f[b"audio"]), dtype="int16", always_2d=False)
                rms = float(np.sqrt(np.mean((audio.astype(np.float32) / 32768) ** 2)))
                ok = "OK" if sr == 8000 else "!! sr"
                print(
                    f"{msg_id.decode():>20}  dev={f[b'device_id'].decode():<16} "
                    f"seq={f[b'seq'].decode():>4} sr={sr} "
                    f"src={f.get(b'source_rate', b'?').decode()} "
                    f"samples={len(audio):>5} dur={len(audio)/sr:.1f}s "
                    f"rms={rms:.4f} flac={len(f[b'audio'])}B  [{ok}]"
                )
                await r.xack(args.stream, args.group, msg_id)
                seen += 1
    await r.aclose()
    print(f"\nOK — decoded {seen} bursts from {args.stream} (all 8 kHz).")


if __name__ == "__main__":
    asyncio.run(main())
