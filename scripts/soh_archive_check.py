#!/usr/bin/env python3
"""Hourly SoH -> archive coverage check (OWA/audio stations).

For every AUDIO station that reported SoH in the last 2h (older than a ~15-min
flush grace, so its audio should already be archived), confirm it also has
archived audio (audio_catalog) touching the window. Flag stations with SoH but no
archive and classify the likely cause.

Read-only. Gov Cosmos (`drone` DB: soh_history, audio_catalog) via `az login`
(AzureCliCredential) — no keys. Usage: python soh_archive_check.py [--hours 2]
"""
from __future__ import annotations

import argparse
import os
import time

os.environ.setdefault("AZURE_AUTHORITY_HOST", "https://login.microsoftonline.us")

ENDPOINT = "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/"
# device_id prefixes that are monitors (report SoH, never archive their own audio).
MONITOR_PREFIXES = ("BENCH-", "GAUGER-")
FLUSH_GRACE_MIN = 15   # audio newer than this may still be buffering — don't expect it yet


def _db():
    from azure.cosmos import CosmosClient
    from azure.identity import AzureCliCredential
    return CosmosClient(ENDPOINT, credential=AzureCliCredential()).get_database_client("drone")


def _distinct(container, field, lo, hi=None):
    q = f"SELECT DISTINCT c.device_id FROM c WHERE c.{field} >= {lo}"
    if hi is not None:
        q += f" AND c.{field} <= {hi}"
    return {r["device_id"] for r in container.query_items(query=q, enable_cross_partition_query=True)
            if r.get("device_id")}


def _is_monitor(dev: str) -> bool:
    return dev.upper().startswith(MONITOR_PREFIXES)


def _last_archive_ms(cat, dev: int) -> int | None:
    r = list(cat.query_items(
        query="SELECT TOP 1 c.last_captured_ms FROM c WHERE c.device_id=@d ORDER BY c.last_captured_ms DESC",
        parameters=[{"name": "@d", "value": dev}], partition_key=dev))
    return int(r[0]["last_captured_ms"]) if r and r[0].get("last_captured_ms") is not None else None


# Clock-skew: the SoH's real receive time (Cosmos `_ts`, set on write) vs the
# station's own `captured_ms`. Near-zero when synced; a big gap means the STATION
# clock is wrong (e.g. MV12A ~17h slow -> its audio + detections are misdated). NOTE:
# use SoH `_ts`, NOT audio_catalog written-vs-captured — the latter also picks up the
# archiver's re-flush/merge lag and false-flags healthy stations (EJ0B8/JB101).
SKEW_FLAG_MIN = 5  # minutes of (received - captured) beyond which we call it drift


def _clock_skew_min(soh, dev: str) -> float | None:
    r = list(soh.query_items(
        query="SELECT TOP 1 c.captured_ms, c._ts FROM c WHERE c.device_id=@d "
              "ORDER BY c.captured_ms DESC",
        parameters=[{"name": "@d", "value": dev}], partition_key=dev))
    if not r:
        return None
    cm, ts = r[0].get("captured_ms"), r[0].get("_ts")
    if cm is None or ts is None:
        return None
    return (int(ts) * 1000 - int(cm)) / 60000.0   # real receive - station capture, minutes


def _ago(now_ms: int, ms: int | None) -> str:
    if ms is None:
        return "never"
    m = (now_ms - ms) / 60000.0
    return f"{m:.0f}m ago" if m < 120 else f"{m/60:.1f}h ago"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=2.0)
    args = ap.parse_args()

    db = _db()
    soh = db.get_container_client("soh_history")
    cat = db.get_container_client("audio_catalog")

    now = int(time.time() * 1000)
    win_lo = now - int(args.hours * 3600 * 1000)
    soh_hi = now - FLUSH_GRACE_MIN * 60 * 1000  # only SoH old enough to expect flushed audio

    soh_all = _distinct(soh, "captured_ms", win_lo, soh_hi)
    audio = sorted(d for d in soh_all if not _is_monitor(d))
    monitors = sorted(d for d in soh_all if _is_monitor(d))
    archived = _distinct(cat, "last_captured_ms", win_lo)

    missing = sorted(set(audio) - archived)
    covered = sorted(set(audio) & archived)

    print(f"=== SoH->archive check  window={args.hours:.0f}h  {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now/1000))} ===")
    print(f"audio stations w/ SoH: {len(audio)}   monitors(excluded): {len(monitors)}")
    print(f"  covered (SoH + archive): {len(covered)}")
    print(f"  MISSING (SoH, no archive in {args.hours:.0f}h): {len(missing)}")

    # --- clock-skew scan over the SoH audio stations (SoH receive-time vs captured) ---
    skewed = []
    for d in audio:
        s = _clock_skew_min(soh, d)
        if s is not None and abs(s) > SKEW_FLAG_MIN:
            skewed.append((d, s))
    skewed.sort(key=lambda x: -abs(x[1]))
    if skewed:
        print(f"\nCLOCK SKEW ({len(skewed)} station(s) > {SKEW_FLAG_MIN}m SoH received-vs-captured — STATION clock, not archiver):")
        for d, s in skewed:
            mag = f"{abs(s)/60:.1f}h" if abs(s) >= 120 else f"{abs(s):.0f}m"
            print(f"  {d:8s} : ~{mag} {'ahead' if s < 0 else 'behind'} real time")
    else:
        print("\nclock skew: none > %dm — all station clocks look sane." % SKEW_FLAG_MIN)

    if not missing:
        print("OK: every SoH audio station has recent archived data.")
        return 1 if skewed else 0

    # Diagnose each missing station: when did it last archive at all?
    never, stale = [], []
    for d in missing:
        la = _last_archive_ms(cat, d)
        (never if la is None else stale).append((d, la))
    frac = len(missing) / max(1, len(audio))
    systemic = frac >= 0.5

    print("\nMISSING detail (device : last archive):")
    for d, la in stale:
        print(f"  {d:8s} : {_ago(now, la)}")
    for d, _ in never:
        print(f"  {d:8s} : never archived (may be mis-classified / audio path never up)")

    print("\nDIAGNOSIS:")
    if systemic:
        print(f"  SYSTEMIC ({len(missing)}/{len(audio)} audio stations missing) -> likely an ARCHIVER"
              f" issue (backlog/outage or a mid-deploy transition), not per-station. Check"
              f" archiver-owa: replica health, PEL depth on audio_bursts_owa, recent flush lines.")
    else:
        recent = [d for d, la in stale if la and (now - la) < 6 * 3600 * 1000]
        if recent:
            print(f"  PER-STATION: {', '.join(recent)} archived recently but not in the last"
                  f" {args.hours:.0f}h -> ARCHIVER SUSPECT (was flowing, stopped). Check archiver"
                  f" logs for these device_ids + whether bursts still arrive on audio_bursts_owa.")
        if never:
            print(f"  {', '.join(d for d,_ in never)}: never archived -> probably NOT an archiver"
                  f" issue (monitor-only / audio path never established).")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
