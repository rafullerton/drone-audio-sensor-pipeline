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

# --- Container / managed-identity deployment overrides -----------------------
# When these are set (on the Container App), the watchdog runs as a passwordless
# SERVICE: Cosmos via AAD (DefaultAzureCredential + the shared identity's Cosmos
# Data Contributor role) and Redis via the injected redis-url secret — no `az`
# CLI, no control-plane key listing. When ABSENT, the functions fall back to the
# operator-CLI path below (az-fetched keys) so a local `scripts/quarantine_watch.py`
# run still works exactly as documented in the runbook.
COSMOS_ENDPOINT_MI = os.environ.get("QUARANTINE_COSMOS_ENDPOINT", "")
COSMOS_DB = os.environ.get("QUARANTINE_COSMOS_DATABASE", "drone")
REDIS_URL = os.environ.get("QUARANTINE_REDIS_URL", "")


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
    if COSMOS_ENDPOINT_MI:                       # service path — passwordless AAD
        from azure.identity import DefaultAzureCredential
        c = CosmosClient(COSMOS_ENDPOINT_MI, credential=DefaultAzureCredential())
        db = COSMOS_DB
    else:                                        # operator-CLI path — az-fetched key
        key = az("cosmosdb", "keys", "list", "-g", RG, "-n", COSMOS, "--type", "keys",
                 "--query", "primaryMasterKey", "-o", "tsv")
        c = CosmosClient(COSMOS_ENDPOINT, credential=key)
        db = "drone"
    cont = c.get_database_client(db).get_container_client("detections")
    lo = int((time.time() - window_min * 60) * 1000)
    q = ("SELECT c.device_id,c.captured_ms,c.lat,c.lon FROM c "
         "WHERE c.captured_ms>=@lo AND c.confirmed=true "
         "AND (NOT IS_DEFINED(c.kind) OR c.kind!='voice')")
    out: dict[str, list] = {}
    for r in cont.query_items(query=q, parameters=[{"name": "@lo", "value": lo}],
                              enable_cross_partition_query=True):
        out.setdefault(r["device_id"], []).append(r)
    return out


# The flood/clock checks need ONLY (device_id, captured_ms), but XREVRANGE
# returns whole entries — audio bodies included — so the sample size IS the
# Redis memory/bandwidth cost (client output buffer counts in used_memory).
# count=8000 read the whole 10k ring (~220 MB every scan once the ring ran at
# full depth, 2026-07-09 incident: periodic ~28% memory spikes on the C1).
# A flood by definition dominates the newest tail, so a small sample loses no
# detection power; it only shortens the effective window (~600 entries ≈ the
# last several minutes of fleet flow — comfortably more than one 5-min scan).
BURST_SAMPLE = int(os.environ.get("QUARANTINE_BURST_SAMPLE", "600"))

_rds = None  # reuse the connection across --interval scans (was reconnect+key-fetch per scan)


def _redis_conn():
    global _rds
    if _rds is not None:
        return _rds
    import redis
    if REDIS_URL:                                # service path — injected secret URL
        _rds = redis.Redis.from_url(REDIS_URL, decode_responses=False, socket_timeout=20)
    else:                                        # operator-CLI path — az-fetched key
        key = az("redis", "list-keys", "-g", RG, "-n", REDIS_NAME, "--query", "primaryKey", "-o", "tsv")
        _rds = redis.Redis(host=REDIS_HOST, port=6380, password=key, ssl=True,
                           decode_responses=False, socket_timeout=20)
    return _rds


def recent_bursts(window_min: int) -> dict:
    """{device_id: [captured_ms...]} from a COUNT-capped audio_bursts tail sample."""
    global _rds
    lo = int((time.time() - window_min * 60) * 1000)
    out: dict[str, list] = {}
    try:
        entries = _redis_conn().xrevrange("audio_bursts", count=BURST_SAMPLE)
    except Exception:
        _rds = None  # drop the cached conn (server closed it); retry fresh once
        entries = _redis_conn().xrevrange("audio_bursts", count=BURST_SAMPLE)
    for _id, f in entries:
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
    print(f"quarantine scan (window {args.window}m, fp_max {args.fp_max}, max_kmh {args.max_kmh}, "
          f"burst_sample {BURST_SAMPLE})"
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
    # Defaults read from env so the Container App runs with NO args (looping,
    # alert-only); a local CLI run still overrides via flags. Env interval 0 =
    # single pass (preserves the documented one-shot CLI behaviour).
    def _envf(name, d): return float(os.environ.get(name, d))
    def _envi(name, d): return int(os.environ.get(name, d))
    enforce_env = os.environ.get("QUARANTINE_ENFORCE", "").lower() in ("1", "true", "yes")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--window", type=int, default=_envi("QUARANTINE_WINDOW_MIN", "60"), help="lookback minutes")
    p.add_argument("--fp-max", type=int, default=_envi("QUARANTINE_FP_MAX", "12"), help="max confirmed detections/window before flag")
    p.add_argument("--max-kmh", type=float, default=_envf("QUARANTINE_MAX_KMH", "200"), help="max plausible sensor speed")
    p.add_argument("--burst-factor", type=float, default=_envf("QUARANTINE_BURST_FACTOR", "1.5"), help="x over cadence max = flood")
    p.add_argument("--enforce", action="store_true", default=enforce_env,
                   help="auto-revoke flagged devices (default: alert-only; QUARANTINE_ENFORCE=1 to enable)")
    p.add_argument("--platform", choices=["iot", "knox"], default=os.environ.get("QUARANTINE_PLATFORM", "iot"))
    p.add_argument("--interval", type=int, default=_envi("QUARANTINE_INTERVAL", "0"), help="loop every N seconds (0 = one pass)")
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
