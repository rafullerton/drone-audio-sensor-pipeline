#!/usr/bin/env python3
"""Backfill SoH into historical archive manifests.

Going forward the archiver embeds each hour's SoH into the manifest at flush
(sensor_info + soh_records). This backfills the manifests written BEFORE that, so
older archived hours become self-describing too. ONLY the manifest blobs are
touched (small JSON under `manifests/`, Cool/always-online) — the FLACs are never
read, so nothing is rehydrated.

For each manifest missing SoH we read the sensor's `soh_history` for the hour and
attach it (same shape as the live embed). A sensor that reports no self-SoH gets
its co-located Bench/Gauger monitor's records attributed to it, via the static
KNOWN_KIT map (mirrors admin `_RD_MATCH`). NOTE: the auto co-location pairing lives
in Redis (`sensors:pairing`) which this out-of-cluster script can't read; the LIVE
sweep already writes those into the station's own soh_history going forward, so
recent hours are covered by the station query below. `soh_history` has a 90-day
Cosmos TTL, so SoH for hours older than that is gone — those manifests can't be
backfilled and their stations show up in the "missing" report.

SAFE BY DEFAULT — dry run unless --apply. Idempotent/resumable: a manifest that
already has `soh_records` is skipped. --since-days bounds work to the recoverable
window (default 90, matching the TTL). Requires Storage Blob Data Contributor +
Cosmos Data Reader for the caller's identity (passwordless DefaultAzureCredential).
Apply writes use the ETag from the exact downloaded manifest; a concurrent live
hour commit wins with HTTP 412 and is skipped rather than having its audio pointer
restored to the older generation.

Usage:
  python scripts/backfill_manifest_soh.py                  # dry run, last 90 days
  python scripts/backfill_manifest_soh.py --apply
  python scripts/backfill_manifest_soh.py --since-days 30 --limit 500 --apply
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import pathlib
import time
from collections import defaultdict

ROOT = pathlib.Path(__file__).resolve().parent.parent
BLOB_URL = os.environ.get("ARCHIVE_BLOB_URL",
                          "https://droneaudioarchmchmr.blob.core.usgovcloudapi.net")
CONTAINER = os.environ.get("ARCHIVE_CONTAINER", "audio")
MANIFEST_PREFIX = os.environ.get("MANIFEST_PREFIX", "manifests/")
COSMOS_EP = os.environ.get("COSMOS_ENDPOINT",
                           "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/")
COSMOS_DB = os.environ.get("COSMOS_DATABASE", "drone")
SOH_CONTAINER = os.environ.get("COSMOS_SOH_HISTORY_CONTAINER", "soh_history")


def _load(path: pathlib.Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _download_manifest(blob_client):
    """Read one manifest and the ETag for exactly those downloaded bytes."""
    downloader = blob_client.download_blob()
    doc = json.loads(downloader.readall())
    props = getattr(downloader, "properties", None)
    etag = props.get("etag") if isinstance(props, dict) else getattr(props, "etag", None)
    if etag is None:
        # A separate HEAD could observe a newer generation than the bytes above,
        # pairing an old pointer with a new ETag and defeating the If-Match fence.
        # Fail closed unless the GET response itself supplies its exact ETag.
        raise RuntimeError("manifest GET did not return an ETag")
    return doc, etag


def _upload_manifest_if_current(
    blob_client, doc, *, etag, standard_blob_tier, content_settings,
):
    """Publish metadata only if the manifest still matches the downloaded pair."""
    from azure.core import MatchConditions

    blob_client.upload_blob(
        json.dumps(doc, indent=2).encode(),
        overwrite=True,
        etag=etag,
        match_condition=MatchConditions.IfNotModified,
        standard_blob_tier=standard_blob_tier,
        content_settings=content_settings,
    )


def _read_soh_window(soh, device_id, first_ms, last_ms, cap):
    """Every soh_history heartbeat for device_id in [first_ms,last_ms], stripped of
    Cosmos system fields. Single-partition range query. [] on any failure/missing."""
    if not device_id or first_ms is None or last_ms is None:
        return []
    try:
        items = soh.query_items(
            query=("SELECT * FROM c WHERE c.device_id=@d "
                   "AND c.captured_ms>=@a AND c.captured_ms<=@b ORDER BY c.captured_ms ASC"),
            parameters=[{"name": "@d", "value": device_id},
                        {"name": "@a", "value": first_ms}, {"name": "@b", "value": last_ms}],
            partition_key=device_id)
        out = []
        for it in items:
            out.append({k: v for k, v in it.items() if not k.startswith("_")})
            if len(out) >= cap:
                break
        return out
    except Exception:  # noqa: BLE001 — best-effort
        return []


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write manifests (default: dry run)")
    ap.add_argument("--since-days", type=int, default=90, help="only hours within N days (TTL=90)")
    ap.add_argument("--skip-recent-hours", type=int, default=2,
                    help="skip the newest N hours (the live embed covers them; avoids racing a re-flush)")
    ap.add_argument("--limit", type=int, default=0, help="cap manifests processed (0=all)")
    ap.add_argument("--prefix", default=MANIFEST_PREFIX, help="manifest name prefix filter")
    ap.add_argument("--max-records", type=int, default=10000, help="cap embedded heartbeats/hour")
    ap.add_argument("--now-ms", type=int, default=0,
                    help="current epoch ms for the --since-days cutoff (default: now)")
    args = ap.parse_args()
    if not args.now_ms:
        args.now_ms = int(time.time() * 1000)

    soh_mod = _load(ROOT / "archiver/src/archiver/soh.py", "_arch_soh")
    attach_soh = soh_mod.attach_soh
    kit_mod = _load(ROOT / "ingest/src/ingest/soh_history.py", "_ing_soh")
    gov_to_monitor = {gov: bench for bench, gov in kit_mod.KNOWN_KIT.items()}  # station -> monitor

    from azure.core.exceptions import ResourceModifiedError
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import BlobServiceClient, ContentSettings, StandardBlobTier

    cred = DefaultAzureCredential()
    # Blob: this account is accessed by account KEY, not AAD (the MI/user hold no
    # Storage Blob Data role). Prefer a connection string in ARCHIVE_BLOB_CONN when
    # set (the caller supplies their own key — nothing is stored here); else AAD.
    conn = os.environ.get("ARCHIVE_BLOB_CONN")
    if conn:
        blob = BlobServiceClient.from_connection_string(conn).get_container_client(CONTAINER)
    else:
        blob = BlobServiceClient(BLOB_URL, credential=cred).get_container_client(CONTAINER)
    # Cosmos: AAD (the caller's identity / MI holds Cosmos data access).
    soh = (CosmosClient(COSMOS_EP, credential=cred)
           .get_database_client(COSMOS_DB).get_container_client(SOH_CONTAINER))

    cutoff_ms = args.now_ms - args.since_days * 86_400_000
    recent_ms = args.now_ms - args.skip_recent_hours * 3_600_000
    _json_ct = ContentSettings(content_type="application/json")
    mode = "APPLY" if args.apply else "DRY RUN"
    print(f"[{mode}] backfill SoH into manifests under {args.prefix} "
          f"(hours within {args.since_days}d; TTL-bounded)")

    seen = touched = embedded = already = old = recent = no_soh = conflicts = 0
    # per station: [manifests_in_window, manifests_that_got_soh]
    per_station = defaultdict(lambda: [0, 0])
    for b in blob.list_blobs(name_starts_with=args.prefix):
        if not b.name.endswith(".manifest.json"):
            continue
        seen += 1
        if args.limit and (touched + already + old + recent + no_soh + conflicts) >= args.limit:
            break
        bc = blob.get_blob_client(b.name)
        try:
            doc, manifest_etag = _download_manifest(bc)
        except Exception as e:  # noqa: BLE001
            print(f"  read failed {b.name}: {e}")
            continue
        if "soh_records" in doc:
            already += 1
            continue
        first, last = doc.get("first_captured_ms"), doc.get("last_captured_ms")
        dev = doc.get("device_id")
        hour_ms = last if isinstance(last, (int, float)) else None
        if isinstance(hour_ms, (int, float)) and hour_ms < cutoff_ms:
            old += 1          # older than the soh_history TTL — unrecoverable
            continue
        if isinstance(hour_ms, (int, float)) and hour_ms > recent_ms:
            recent += 1        # the live embed handles these; don't race a re-flush
            continue
        per_station[dev][0] += 1
        recs = _read_soh_window(soh, dev, first, last, args.max_records)
        # KNOWN_KIT monitor attribution: pull the co-located monitor's records too.
        mon = gov_to_monitor.get(dev)
        if mon:
            for r in _read_soh_window(soh, mon, first, last, args.max_records):
                recs.append({**r, "soh_source": "gauger", "monitor_id": mon})
        recs.sort(key=lambda r: r.get("captured_ms") or 0)
        if not recs:
            no_soh += 1
            continue
        attach_soh(doc, recs)
        if args.apply:
            try:
                _upload_manifest_if_current(
                    bc, doc, etag=manifest_etag,
                    standard_blob_tier=StandardBlobTier.COOL,
                    content_settings=_json_ct,
                )
            except ResourceModifiedError:
                # A live late-burst commit won the race. Never restore the older
                # audio pointer; a later backfill run can enrich the new manifest.
                conflicts += 1
                print(f"  changed concurrently; skipped {b.name}")
                continue
        per_station[dev][1] += 1
        embedded += len(recs)
        touched += 1
        if touched % 200 == 0:
            print(f"  … {touched} manifests backfilled ({embedded} records)")

    verb = "backfilled" if args.apply else "would backfill"
    print(f"\nscanned {seen} manifests: {verb} {touched} ({embedded} SoH records), "
          f"already-had {already}, out-of-window(>{args.since_days}d) {old}, "
          f"skipped-recent {recent}, concurrent-change {conflicts}, "
          f"no-SoH-found {no_soh}")

    # Stations for which metadata was MISSING: had in-window manifests but 0 of them
    # could be given SoH (no self-report and no recoverable monitor SoH).
    missing = sorted(dev for dev, (n, got) in per_station.items() if n and got == 0)
    print(f"\n=== stations with MISSING SoH metadata ({len(missing)}) ===")
    for dev in missing:
        print(f"  {dev}  ({per_station[dev][0]} manifests, 0 with SoH)")
    if not args.apply:
        print("\n(dry run — no writes. re-run with --apply.)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
