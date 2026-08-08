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

# NOTE: no clock-skew check here. `received - captured` (from any Cosmos source)
# conflates a wrong station clock with late/erratic delivery and staleness — e.g.
# EJ0B8's ENSCO unit delivers audio in late, jumbled batches, which reads as "skew"
# but isn't. There's no reliable way to isolate clock skew from the archive/SoH
# timestamps alone, so this check stays focused on ARCHIVE COVERAGE only.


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

    if not missing:
        print("OK: every SoH audio station has recent archived data.")
        return 0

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
