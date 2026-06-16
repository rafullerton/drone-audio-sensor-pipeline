#!/usr/bin/env python3
"""Read-only Redis stream health + DROP check for the pipeline.

The admin /pipeline page shows per-group lag; this script adds the one failure
that page can't see: a group whose last-delivered-id has fallen behind the
stream's first retained entry — meaning MAXLEN trim outran delivery and bursts
were silently lost. Run it during load tests (e.g. each ramp step of the 1k
stress test, docs/STRESS_TEST_1K.md).

Usage:
    export REDIS_HOST=drone-audio-redis-mchmr.redis.cache.usgovcloudapi.net
    export REDIS_KEY="$(az redis list-keys -g BattleLabAFTAC -n drone-audio-redis-mchmr \
        --query primaryKey -o tsv)"   # keep out of shell history / transcripts
    python3 scripts/redis_stream_check.py

Exit status: 0 = healthy, 1 = a group is dropping (trim outran delivery) or
lag >= 60 s. Needs only the `redis` package.
"""
import os
import sys
import time

import redis

STREAMS = [
    # audio_bursts_raw removed: the voice gate is now a parallel consumer group
    # ("ast") on audio_bursts, not a relay from a pre-filter stream.
    ("audio_bursts", 6000),         # groups: detector, resampler, archiver, ast (voice gate)
    ("audio_bursts_8k", 100),       # buffer/tap stream: no group, pins at cap by design
    ("detection_candidates", 5000),
    ("detections", None),
]
LAG_ALARM_S = 60.0

dec = lambda b: b.decode() if isinstance(b, bytes) else b
id_ms = lambda i: int(dec(i).split("-")[0]) if i and dec(i) not in ("0-0", "") else 0


def main() -> int:
    r = redis.Redis(
        host=os.environ["REDIS_HOST"], port=6380, password=os.environ["REDIS_KEY"],
        ssl=True, decode_responses=False, socket_timeout=15,
    )
    now_ms = int(time.time() * 1000)
    bad = 0
    info_all = r.info()
    print(f"redis: {info_all['used_memory_human']}/{info_all.get('maxmemory_human')} "
          f"({100*info_all['used_memory']/max(info_all.get('maxmemory') or 1, 1):.0f}%), "
          f"{info_all['instantaneous_ops_per_sec']} ops/s, "
          f"{info_all['connected_clients']} clients, evicted={info_all['evicted_keys']}")
    if info_all["evicted_keys"]:
        print("  *** EVICTIONS — allkeys-lru is throwing keys away; reduce memory now ***")
        bad += 1
    for stream, cap in STREAMS:
        try:
            xlen = r.xlen(stream)
            sinfo = {dec(k): v for k, v in r.xinfo_stream(stream).items()}
        except redis.ResponseError as e:
            print(f"\n== {stream}: ERROR {e}")
            continue
        first = sinfo.get("first-entry")
        first_id = dec(first[0]) if first else None
        first_ms = id_ms(first[0]) if first else 0
        newest_ms = id_ms(sinfo.get("last-generated-id"))
        capstr = f"{xlen}/{cap} ({100 * xlen // cap}%)" if cap else f"{xlen} (no cap)"
        retention = (newest_ms - first_ms) / 1000 if first_ms else 0
        print(f"\n== {stream}: XLEN {capstr}; retention {retention:.0f}s; "
              f"newest {max(0.0, (now_ms - newest_ms) / 1000):.1f}s ago")
        try:
            groups = r.xinfo_groups(stream)
        except redis.ResponseError:
            groups = []
        for g in groups:
            g = {dec(k): v for k, v in g.items()}
            name = dec(g["name"])
            deliv_ms = id_ms(g.get("last-delivered-id"))
            lag_s = max(0.0, (newest_ms - deliv_ms) / 1000) if deliv_ms else None
            pending = int(g.get("pending") or 0)
            cons = [{dec(k): v for k, v in c.items()} for c in r.xinfo_consumers(stream, name)]
            active = sum(1 for c in cons if int(c["idle"]) <= 30_000)
            notes = []
            if first_ms and deliv_ms and deliv_ms < first_ms:
                notes.append(f"*** DROPPING: trim outran delivery by {(first_ms - deliv_ms) / 1000:.0f}s ***")
                bad += 1
            if lag_s is not None and lag_s >= LAG_ALARM_S:
                notes.append(f"*** LAG {lag_s:.0f}s ***")
                bad += 1
            print(f"   group {name:14s} lag {lag_s if lag_s is not None else '?':>6}s  "
                  f"pending {pending:>5}  consumers {active} active/{len(cons) - active} stale  "
                  + " ".join(notes))
    print(f"\n{'UNHEALTHY' if bad else 'healthy'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
