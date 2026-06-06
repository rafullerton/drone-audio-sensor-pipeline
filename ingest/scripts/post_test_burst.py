#!/usr/bin/env python3
"""Post test bursts to the ingest, mimicking the phone's AudioUploader.

Generates a real 5s 16kHz FLAC burst if soundfile is available, otherwise sends
placeholder bytes (the ingest stores the body verbatim either way).

    python scripts/post_test_burst.py --url http://localhost:8080/v1/bursts --count 3
"""

from __future__ import annotations

import argparse
import io
import time
import urllib.request


def make_flac(seconds: float = 5.0, sr: int = 16000) -> tuple[bytes, str]:
    try:
        import numpy as np
        import soundfile as sf
    except Exception:
        return (b"PLACEHOLDER-NOT-FLAC" * 64, "pcm16")
    n = int(seconds * sr)
    rng = np.random.default_rng(0)
    sig = (rng.standard_normal(n) * 3000).astype("int16")
    buf = io.BytesIO()
    sf.write(buf, sig, sr, format="FLAC", subtype="PCM_16")
    return buf.getvalue(), "flac"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--url", default="http://localhost:8080/v1/bursts")
    p.add_argument("--device-id", default="PHONE-PATRICK-001")
    p.add_argument("--token", default="")
    p.add_argument("--count", type=int, default=1)
    args = p.parse_args()

    flac, codec = make_flac()
    for seq in range(1, args.count + 1):
        headers = {
            "x-device-id": args.device_id,
            "x-seq": str(seq),
            "x-captured-ms": str(int(time.time() * 1000)),
            "x-sample-rate": "16000",
            "x-duration-ms": "5000",
            "x-codec": codec,
            "x-origin": "device",
            "x-site": "Patrick SFB coast - test",
            "x-lat": "28.2150",
            "x-lon": "-80.6005",
            "Content-Type": "application/octet-stream",
        }
        if args.token:
            headers["Authorization"] = f"Bearer {args.token}"
        req = urllib.request.Request(args.url, data=flac, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"seq {seq}: HTTP {resp.status} {resp.read().decode()}")


if __name__ == "__main__":
    main()
