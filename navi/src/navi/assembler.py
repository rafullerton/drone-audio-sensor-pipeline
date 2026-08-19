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
  ASSEMBLER_RECLAIM_IDLE_MS      orphan age before reclaim (default 300000 = 5 min)
  ASSEMBLER_RECLAIM_INTERVAL_S   reclaim sweep period (default 300; 0 disables)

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


def _reclaim(r, stream: bytes | str, group: str, consumer: str,
             idle_ms: int, limit: int = 10_000):
    """Take back entries delivered to a dead consumer, and purge dangling refs.

    WHY THIS EXISTS. `xreadgroup(..., ">")` only ever serves NEW entries, so an
    entry delivered but not acked — the pod was killed partway through a
    `count=16` batch — sits in the PEL forever. Nothing else revisits it. Observed
    live 2026-08-19: 68 entries stuck in `navi-assembler`, oldest 198 h, every one
    `times_delivered=1` (a working reclaim would have incremented that). The audio
    was archived by the archiver's own group, but never reached Navi.

    ⚠ Redis here is **6.0.14** — `XAUTOCLAIM` does not exist (6.2+) and 6.0 does
    NOT auto-purge PEL refs to trimmed entries. So this is the explicit
    XPENDING -> XCLAIM dance, the same pattern `detector/consumer.py::_reclaim`
    already runs against this cache. XCLAIM's min-idle still protects entries a
    live consumer is genuinely working on.

    Entries the stream has since TRIMMED come back as (None, None) — those get
    XACKed by their original id to clear the dangling ref, which is the only way
    the 198 h backlog above can ever leave the PEL.

    Returns [(entry_id, fields)] for the caller to process exactly like live ones.
    """
    out, scanned, purged = [], 0, 0
    # Ids already claimed in THIS sweep. XCLAIM does not ack — it REASSIGNS, so a
    # just-claimed entry is still pending with its idle timer reset. Once idle
    # passes the threshold again it re-qualifies, and without this guard the sweep
    # re-claims the same ids until it hits `limit`. Caught by a live proof against
    # Redis 6.0.14 with a deliberately tiny idle_ms; a fake client had hidden it,
    # and production's 5-minute default would have hidden it too.
    seen: set = set()
    while scanned < limit:
        try:
            pend = r.xpending_range(stream, group, min="-", max="+", count=200)
        except Exception as e:                      # never take the loop down
            log.warning("reclaim: xpending failed: %s", e)
            break
        if not pend:
            break
        old_ids = [p for p in pend
                   if int(p.get("time_since_delivered", 0) or 0) >= idle_ms]
        if not old_ids:
            break            # the rest are live/recent — leave them alone
        ids = [p["message_id"] for p in old_ids if p["message_id"] not in seen]
        if not ids:
            break            # this page is entries we already handled this sweep
        seen.update(ids)
        scanned += len(ids)
        try:
            claimed = r.xclaim(stream, group, consumer, idle_ms, ids)
        except Exception as e:
            log.warning("reclaim: xclaim failed: %s", e)
            break
        existing = set()
        for msg_id, fields in claimed:
            if msg_id is None or fields is None:
                continue                            # trimmed — cleared below
            existing.add(msg_id)
            out.append((msg_id, fields))
        dangling = [i for i in ids if i not in existing]
        if dangling:
            r.xack(stream, group, *dangling)
            purged += len(dangling)
        if len(old_ids) < len(pend):
            break            # hit the live boundary; everything older is handled
    if scanned:
        log.info("reclaim: scanned=%d reprocessing=%d trimmed-purged=%d",
                 scanned, len(out), purged)
    return out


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
    reclaim_idle_ms = int(_env("ASSEMBLER_RECLAIM_IDLE_MS", "300000"))
    reclaim_every_s = float(_env("ASSEMBLER_RECLAIM_INTERVAL_S", "300"))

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

    def handle(entry_id, fields) -> None:
        """One burst -> maybe one emitted window. Always ACKs, so an entry can
        never be delivered-but-forgotten by the normal path."""
        nonlocal emitted
        eid = entry_id.decode() if isinstance(entry_id, bytes) else str(entry_id)
        dev = fields.get(b"device_id", b"").decode("utf-8", "replace")
        try:
            sig = burst_fields_to_signal(fields)  # (signal,fs,start,dur,sta,net,chan)
            last_fields[dev] = fields
            stations.add(dev)
            window = w.add(dev, sig)
            if window is None:
                return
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

    # Reclaim FIRST, before the live loop. This is the sweep that actually
    # recovers data: a crash is what orphans entries, so at startup the windower
    # is empty and reclaimed bursts rebuild their windows correctly. Mid-run the
    # sweep still matters, but mostly to purge PEL refs — an old burst arriving
    # beside live data gives a negative span, so `add` returns None and the trim
    # (relative to the newest burst's end) evicts it on the next live burst.
    if reclaim_every_s > 0:
        for entry_id, fields in _reclaim(r, in_stream, group, consumer, reclaim_idle_ms):
            handle(entry_id, fields)
    last_reclaim = time.time()

    while True:
        resp = r.xreadgroup(group, consumer, {in_stream: ">"}, count=16, block=block_ms)
        now = time.time()
        if now - last_stats >= stats_s:
            log.info("assembler stations=%d emitted=%d :: %s",
                     len(stations), emitted, " ".join(sorted(stations)))
            last_stats = now
        if reclaim_every_s > 0 and now - last_reclaim >= reclaim_every_s:
            last_reclaim = now
            for entry_id, fields in _reclaim(r, in_stream, group, consumer, reclaim_idle_ms):
                handle(entry_id, fields)
        if not resp:
            w.evict_idle(now)
            continue
        _key, entries = resp[0]
        for entry_id, fields in entries:
            handle(entry_id, fields)


if __name__ == "__main__":
    raise SystemExit(main())
