#!/usr/bin/env python3
"""READ-ONLY probe: is data being dropped before Phantom (the quad validator)?

A drop-before-Phantom = a stream trimmed at its MAXLEN cap before its consumer group
read the entries. We detect it two ways per relevant (stream, group):
  1. LAG  — entries added but not yet delivered to the group (backlog; growing = falling behind).
  2. TRIM-LOSS — the group's last-delivered-id is OLDER than the stream's first (oldest
     surviving) entry, i.e. entries were trimmed that the group never received. This is
     the definitive "dropped unread" signal.

Only issues XINFO (read-only). Usage:
    RU=$(az containerapp secret show -g BattleLabAFTAC -n drone-audio-admin \
         --secret-name redis-url --query value -o tsv)
    bench_telemetry/.venv/bin/python scripts/pipeline_drop_probe.py "$RU"
"""
import sys, redis

# (stream, cap, the consumer group whose loss means "dropped before Phantom")
PRE_PHANTOM = [
    ("audio_bursts", 10000, "detector"),               # bursts -> Angels Envy detector
    ("detection_candidates", 5000, "validator"),        # candidates -> Phantom (GANON v6p)
    ("detection_candidates_16k", 5000, "validator-specter"),  # Specter path (admin-only)
]

def S(x):  # bytes -> str (ids/names are ascii; audio payload is never touched)
    return x.decode("ascii", "replace") if isinstance(x, (bytes, bytearray)) else x

def norm(d):  # decode only the dict keys (ascii); leave values as-is
    return {S(k): v for k, v in d.items()}

def sid(x):  # "1720000000000-0" -> int ms
    try: return int(S(x).split("-")[0])
    except Exception: return None

def main(url):
    # decode_responses=False: stream entries embed raw audio bytes that are not UTF-8.
    r = redis.from_url(url, socket_connect_timeout=12, socket_timeout=12, decode_responses=False)
    print("PING:", r.ping(), "\n")
    verdict = []
    for stream, cap, group in PRE_PHANTOM:
        try:
            info = norm(r.xinfo_stream(stream))
        except redis.ResponseError as e:
            print(f"[{stream}] no stream ({e})\n"); continue
        length = info["length"]; added = info.get("entries-added")
        # oldest SURVIVING id (no payload): recorded-first-entry-id, else first-entry[0]
        first_id = info.get("recorded-first-entry-id")
        if not first_id and info.get("first-entry"):
            first_id = info["first-entry"][0]
        last_id = info.get("last-generated-id"); maxdel = info.get("max-deleted-entry-id")
        print(f"■ {stream}  len={length}/{cap} ({100*length//cap if cap else 0}% of cap)  "
              f"entries-added={added}  first={S(first_id)}  last={S(last_id)}  max-deleted={S(maxdel)}")
        try:
            groups = [norm(g) for g in r.xinfo_groups(stream)]
        except redis.ResponseError:
            groups = []
        for g in groups:
            name = S(g["name"]); lag = g.get("lag"); pend = g.get("pending")
            ld = g.get("last-delivered-id")
            tag = "  <<< PRE-PHANTOM" if name == group else ""
            drop = ""
            if name == group and first_id and ld and sid(ld) is not None and sid(first_id) is not None:
                if sid(ld) < sid(first_id):
                    drop = "  *** TRIM-LOSS: entries trimmed BEFORE this group read them = DROPPED ***"
                    verdict.append((stream, group, "TRIM-LOSS"))
                elif lag and lag > 0.5 * cap:
                    drop = f"  ** LAG {lag} > 50% of cap — at risk of trim-loss **"
                    verdict.append((stream, group, f"HIGH-LAG {lag}"))
            print(f"    group {name:20} lag={lag} pending={pend} last-delivered={S(ld)}{tag}{drop}")
        print()
    print("=" * 70)
    if not verdict:
        print("VERDICT: no drop-before-Phantom detected — every pre-Phantom group's "
              "last-delivered id is within the surviving stream window, lag under half cap.")
    else:
        print("VERDICT: DROPS / RISK before Phantom:")
        for s, g, why in verdict:
            print(f"  - {s} -> {g}: {why}")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit("usage: pipeline_drop_probe.py <redis-url>")
    main(sys.argv[1])
