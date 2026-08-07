#!/usr/bin/env python3
"""Navi assembler — the "middle tool": bursts -> constant rolling windows.

Consumes the ~5 s OWA bursts on audio_bursts_owa, keeps a per-station rolling
buffer (navi.windower), and every hop emits a complete WINDOW_SECONDS window
(silence-padded across gaps) as one self-contained message on `navi_windows`.

Why this exists: detection on a long window is stateful (a station's bursts must
all reach the SAME buffer), which forced the detector to shard/lease/hash. Moving
the buffering here makes each `navi_windows` message a complete, standalone window,
so the DETECTOR becomes stateless: a plain Redis consumer group round-robins whole
windows across N detector replicas — inherently load-balanced, freely scalable, no
shard math. This assembler is the one stateful piece, so it runs SINGLE-replica.

A window message is structurally just a longer burst (audio=FLAC + the same
metadata keys), so the detector decodes it with the same burst_fields_to_signal
and publishes with the same fields — no special-casing.

Environment
-----------
  REDIS_URL              redis (default redis://localhost:6379/0)
  ASSEMBLER_STREAM       input burst stream (default audio_bursts_owa)
  ASSEMBLER_GROUP        consumer group (default navi-assembler)
  ASSEMBLER_CONSUMER     consumer name (default hostname)
  NAVI_WINDOWS_STREAM    output window stream (default navi_windows)
  NAVI_WINDOWS_MAXLEN    output trim (default 600)
  NAVI_WINDOW_SECONDS    window length (default 150 = 2.5 min)
  NAVI_HOP_SECONDS       emit a window every N new audio-seconds (default 60)
  NAVI_MIN_WINDOW_SECONDS  don't emit until buffer spans this (default = window)
  ASSEMBLER_BLOCK_MS     XREAD block ms (default 5000)
  ASSEMBLER_STATS_SECONDS  station/throughput log period (default 120)

Requires redis-py + soundfile (FLAC encode). Binary-safe (decode_responses=False).
"""
from __future__ import annotations

import io
import logging
import os
import socket
import time

log = logging.getLogger("navi.assembler")


def _env(key: str, default: str | None = None) -> str | None:
    return os.environ.get(key, default)


# Metadata the detector needs to decode + publish a detection; copied verbatim from
# the burst that triggered the window (all a station's bursts share these).
_CARRY = (b"device_id", b"session_id", b"seq", b"codec", b"site", b"origin",
          b"lat", b"lon")


def _flac_bytes(signal, fs: int) -> bytes:
    import numpy as np
    import soundfile as sf
    buf = io.BytesIO()
    sf.write(buf, np.asarray(signal, dtype="float32"), int(fs), format="FLAC")
    return buf.getvalue()


def main() -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    import redis
    from flac_source import burst_fields_to_signal
    from navi.windower import Windower

    url = _env("REDIS_URL", "redis://localhost:6379/0")
    in_stream = _env("ASSEMBLER_STREAM", "audio_bursts_owa")
    group = _env("ASSEMBLER_GROUP", "navi-assembler")
    consumer = _env("ASSEMBLER_CONSUMER", socket.gethostname())
    out_stream = _env("NAVI_WINDOWS_STREAM", "navi_windows")
    out_maxlen = int(_env("NAVI_WINDOWS_MAXLEN", "600"))
    block_ms = int(_env("ASSEMBLER_BLOCK_MS", "5000"))
    stats_s = float(_env("ASSEMBLER_STATS_SECONDS", "120"))

    window_s = float(_env("NAVI_WINDOW_SECONDS", "150"))
    hop_s = float(_env("NAVI_HOP_SECONDS", "60"))
    min_window_s = float(_env("NAVI_MIN_WINDOW_SECONDS", str(window_s)))
    w = Windower(window_s=window_s, hop_s=hop_s, min_window_s=min_window_s)
    last_fields: dict[str, dict] = {}   # per-station latest burst metadata

    r = redis.from_url(url)
    try:
        r.xgroup_create(in_stream, group, id="$", mkstream=True)
    except redis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    log.info("navi assembler up; %s (group=%s) -> %s  window=%.0fs hop=%.0fs",
             in_stream, group, out_stream, window_s, hop_s)

    stations: set[str] = set()
    emitted = 0
    last_stats = time.time()
    while True:
        resp = r.xreadgroup(group, consumer, {in_stream: ">"}, count=16, block=block_ms)
        now = time.time()
        if now - last_stats >= stats_s:
            log.info("assembler stations=%d emitted=%d :: %s",
                     len(stations), emitted, " ".join(sorted(stations)))
            last_stats = now
        if not resp:
            w.evict_idle(now)
            continue
        _key, entries = resp[0]
        for entry_id, fields in entries:
            eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
            dev = fields.get(b"device_id", b"").decode("utf-8", "replace")
            try:
                sig = burst_fields_to_signal(fields)  # (signal,fs,start,dur,sta,net,chan)
                last_fields[dev] = fields
                stations.add(dev)
                window = w.add(dev, sig)
                if window is None:
                    continue
                buf, fs, start_dt, dur, _dev, _net, _chan = window
                src = last_fields.get(dev, fields)
                now_ms = int(time.time() * 1000)
                msg = {k: src[k] for k in _CARRY if k in src}
                msg[b"audio"] = _flac_bytes(buf, int(fs))
                msg[b"sample_rate"] = str(int(fs)).encode()
                msg[b"captured_ms"] = str(int(start_dt.timestamp() * 1000)).encode()
                msg[b"received_ms"] = str(now_ms).encode()
                msg[b"window_seconds"] = f"{dur:.1f}".encode()
                r.xadd(out_stream, msg, maxlen=out_maxlen, approximate=True)
                emitted += 1
                log.info("%s dev=%s emitted window=%.0fs span (%d bytes flac)",
                         eid, dev, dur, len(msg[b"audio"]))
            except Exception as e:
                log.warning("%s dev=%s assemble ERROR: %s", eid, dev, e)
            finally:
                r.xack(in_stream, group, entry_id)


if __name__ == "__main__":
    raise SystemExit(main())
