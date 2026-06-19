#!/usr/bin/env python3
"""Server-side per-device anomaly quarantine watchdog.

Watches each sensor's recent behaviour and flags (or, with --enforce, revokes) a
device that looks compromised/abused. The three signals from the red-team review:

  1. FP SPIKE        — confirmed detections from a device far above its baseline.
                       Real drones are rare; a sensor suddenly firing many
                       confirmed detections is either a real event or an injection
                       attack. (--fp-max per window.)
  2. IMPOSSIBLE CADENCE — bursts arriving faster than the 5 s capture cadence
                       allows (flooding / replay), or captured_ms jumping
                       backwards / into the future (clock manipulation).
  3. GPS JUMP        — consecutive detections imply movement faster than a fixed
                       sensor could (relocated / spoofed). (--max-kmh.)

ENFORCEMENT IS KNOX-PORTABLE: a flagged device is quarantined via
`sensor_cred.do_revoke`, whose data-plane token kill works regardless of how the
device is managed (IoT-Hub today, Knox later) — see sensor_cred.py. The anomaly
LOGIC here is entirely platform-agnostic (it reads cloud telemetry only).

SAFE BY DEFAULT: alert-only. `--enforce` auto-revokes flagged devices (and
`--enforce` still honours sensor_cred's own --apply semantics via apply=True).
Run once (cron / Container App tick) or loop with --interval.

    scripts/quarantine_watch.py                 # alert-only, one pass
    scripts/quarantine_watch.py --enforce        # auto-revoke flagged devices
"""
from __future__ import annotations

import argparse
import math
import os
import subprocess
import sys
import time

RG = os.environ.get("SENSOR_RG", "BattleLabAFTAC")
COSMOS = os.environ.get("SENSOR_COSMOS", "drone-audio-detections-mchmr-tx")
COSMOS_ENDPOINT = os.environ.get("SENSOR_COSMOS_ENDPOINT",
                                 f"https://{COSMOS}.documents.azure.us:443/")
REDIS_NAME = os.environ.get("SENSOR_REDIS", "drone-audio-redis-mchmr")
REDIS_HOST = os.environ.get("SENSOR_REDIS_HOST", f"{REDIS_NAME}.redis.cache.usgovcloudapi.net")


def az(*args):
    r = subprocess.run(["az", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"az {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def haversine_km(a, b):
    (la1, lo1), (la2, lo2) = a, b
    r = 6371.0
    p1, p2 = math.radians(la1), math.radians(la2)
    dp, dl = math.radians(la2 - la1), math.radians(lo2 - lo1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def recent_detections(window_min: int) -> dict:
    """{device_id: [ {captured_ms, lat, lon}... ]} confirmed, non-voice, in window."""
    from azure.cosmos import CosmosClient
    key = az("cosmosdb", "keys", "list", "-g", RG, "-n", COSMOS, "--type", "keys",
             "--query", "primaryMasterKey", "-o", "tsv")
    c = CosmosClient(COSMOS_ENDPOINT, credential=key)
    cont = c.get_database_client("drone").get_container_client("detections")
    lo = int((time.time() - window_min * 60) * 1000)
    q = ("SELECT c.device_id,c.captured_ms,c.lat,c.lon FROM c "
         "WHERE c.captured_ms>=@lo AND c.confirmed=true "
         "AND (NOT IS_DEFINED(c.kind) OR c.kind!='voice')")
    out: dict[str, list] = {}
    for r in cont.query_items(query=q, parameters=[{"name": "@lo", "value": lo}],
                              enable_cross_partition_query=True):
        out.setdefault(r["device_id"], []).append(r)
    return out


def recent_bursts(window_min: int) -> dict:
    """{device_id: [captured_ms...]} from the live audio_bursts tail."""
    import redis
    key = az("redis", "list-keys", "-g", RG, "-n", REDIS_NAME, "--query", "primaryKey", "-o", "tsv")
    rds = redis.Redis(host=REDIS_HOST, port=6380, password=key, ssl=True,
                      decode_responses=False, socket_timeout=20)
    lo = int((time.time() - window_min * 60) * 1000)
    out: dict[str, list] = {}
    for _id, f in rds.xrevrange("audio_bursts", count=8000):
        dev = f.get(b"device_id", b"").decode(errors="replace")
        cap = int(f.get(b"captured_ms", b"0") or 0)
        if dev and cap >= lo:
            out.setdefault(dev, []).append(cap)
    return out


def evaluate(window_min, fp_max, max_kmh, burst_factor):
    """Return [(device_id, [reasons])] for devices tripping a rule."""
    dets = recent_detections(window_min)
    bursts = recent_bursts(window_min)
    flagged = {}
    expected_bursts = (window_min * 60) / 5.0  # one 5 s burst / 5 s
    now = time.time() * 1000
    for dev in set(dets) | set(bursts):
        reasons = []
        # 1) FP spike
        n = len(dets.get(dev, []))
        if n > fp_max:
            reasons.append(f"FP-spike: {n} confirmed detections in {window_min}m (> {fp_max})")
        # 2) impossible cadence — judged on the CAPTURED-TIME SPAN the bursts
        #    cover, not the raw arrival count. A device reconnecting after an
        #    outage flushes its buffered backlog all at once; those bursts are
        #    legitimate (their captured_ms span the real elapsed capture time),
        #    so counting arrivals would false-fire on every recovery. A true
        #    flood is many bursts whose captured_ms cluster into a span far
        #    shorter than count*5 s. Compare count against the cadence ceiling
        #    for the span they actually cover.
        caps = sorted(bursts.get(dev, []))
        if len(caps) >= 2:
            span_s = max((caps[-1] - caps[0]) / 1000.0, 5.0)  # ≥ one cadence step
            cadence_ceiling = (span_s / 5.0) * burst_factor
            if len(caps) > cadence_ceiling:
                reasons.append(f"flood: {len(caps)} bursts covering only {span_s:.0f}s of capture time "
                               f"(> {burst_factor}x the {span_s/5:.0f} bursts that span allows) — "
                               f"replay/injection, not reconnect catch-up")
        if caps and caps[-1] > now + 120_000:
            reasons.append("clock: newest captured_ms is >2m in the future")
        # monotonicity on the raw (arrival-order) sequence, not the sorted copy:
        raw = bursts.get(dev, [])
        backj = sum(1 for i in range(1, len(raw)) if raw[i] < raw[i - 1] - 30_000)
        if backj > 3:
            reasons.append(f"clock: {backj} backwards captured_ms jumps (replay/spoof)")
        # 3) GPS jump
        pts = [(d["captured_ms"], d.get("lat"), d.get("lon")) for d in dets.get(dev, [])
               if d.get("lat") is not None and d.get("lon") is not None]
        pts.sort()
        for i in range(1, len(pts)):
            dt_h = (pts[i][0] - pts[i - 1][0]) / 3600_000.0
            if dt_h <= 0:
                continue
            km = haversine_km((pts[i - 1][1], pts[i - 1][2]), (pts[i][1], pts[i][2]))
            if km > 1 and km / dt_h > max_kmh:
                reasons.append(f"GPS-jump: {km:.1f}km in {dt_h*60:.0f}m ({km/dt_h:.0f} km/h > {max_kmh})")
                break
        if reasons:
            flagged[dev] = reasons
    return flagged


def run_once(args):
    print(f"quarantine scan (window {args.window}m, fp_max {args.fp_max}, max_kmh {args.max_kmh})"
          + ("  [ENFORCE]" if args.enforce else "  [alert-only]"))
    flagged = evaluate(args.window, args.fp_max, args.max_kmh, args.burst_factor)
    if not flagged:
        print("  no anomalies"); return
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location("sensor_cred", os.path.join(here, "sensor_cred.py"))
    sc = importlib.util.module_from_spec(spec); spec.loader.exec_module(sc)
    for dev, reasons in flagged.items():
        print(f"  ⚠ {dev}")
        for r in reasons:
            print(f"      - {r}")
        if args.enforce:
            # SUSPEND, never disable the anchor. An automated rule must not
            # destroy a remote sensor's IoT identity — that's the durable
            # recovery anchor an unattended-for-months device needs to
            # self-heal on wake. The token kill is recoverable (re-rotate
            # re-issues), so a false positive here is a fixable suspension, not
            # a truck roll. Compromise → disable the anchor by HAND, never auto.
            print(f"      → SUSPEND {dev} (data-plane token kill, recoverable; anchor preserved, platform={args.platform})")
            sc.do_revoke(dev, platform=args.platform, apply=True, wipe=False, compromised=False)
        else:
            print(f"      → would suspend (run with --enforce): scripts/sensor_cred.py revoke {dev} --apply")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--window", type=int, default=60, help="lookback minutes")
    p.add_argument("--fp-max", type=int, default=12, help="max confirmed detections/window before flag")
    p.add_argument("--max-kmh", type=float, default=200.0, help="max plausible sensor speed")
    p.add_argument("--burst-factor", type=float, default=1.5, help="x over cadence max = flood")
    p.add_argument("--enforce", action="store_true", help="auto-revoke flagged devices (default: alert-only)")
    p.add_argument("--platform", choices=["iot", "knox"], default="iot")
    p.add_argument("--interval", type=int, default=0, help="loop every N seconds (0 = one pass)")
    args = p.parse_args()
    while True:
        try:
            run_once(args)
        except Exception as e:
            print(f"  scan error (continuing): {e}")
        if args.interval <= 0:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
