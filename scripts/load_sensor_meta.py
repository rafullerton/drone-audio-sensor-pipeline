#!/usr/bin/env python3
"""Load Site-Tracker sensor metadata into Cosmos `sensor_meta` (+ a JSON snapshot).

The Site Tracker is a Google Sheet maintained OUTSIDE this repo; export it to CSV
and point this at it. Each row that carries an `Azure Name` (our sensor
device_id) becomes one metadata doc keyed by that id — the admin Sensors page
left-joins these and shows a per-sensor "site" dropdown when a doc exists.

Kept lean per the operator's call: NO bookkeeping (no updated_at / raw), NO Knox
Tag / Source. The tracker's Lat/Lon are the EXPECTED deployment location — the
phone's own reported position (already on the sensor) is treated as truth.

Safe by default: prints the plan; pass --apply to write. --prune also deletes
Cosmos docs whose device_id is no longer in the CSV.

  scripts/load_sensor_meta.py --csv "Site Tracker - WORKING COPY.csv"
  scripts/load_sensor_meta.py --csv <file> --apply [--prune] [--json out.json]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys

COSMOS = os.environ.get("SENSOR_META_COSMOS",
                        "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/")
DATABASE = os.environ.get("SENSOR_META_DB", "drone")
CONTAINER = os.environ.get("SENSOR_META_CONTAINER", "sensor_meta")

_AZ = re.compile(r"Az[i]?muth\s*:?\s*0*(\d+)", re.IGNORECASE)


def _clean(v):
    """Strip; treat empty as absent. Kills the odd trailing-space/mojibake."""
    if v is None:
        return None
    s = str(v).replace("â°", "").strip()  # 'â°' degree-sign mojibake
    return s or None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _azimuth(notes):
    if not notes:
        return None
    m = _AZ.search(notes)
    return int(m.group(1)) if m else None


def row_to_doc(row: dict) -> dict | None:
    dev = _clean(row.get("Azure Name"))
    if not dev:
        return None  # only Azure-mapped rows become per-sensor metadata
    doc = {
        "id": dev, "device_id": dev,             # id + partition key
        "site_number": _clean(row.get("Site #")),
        "country_code": _clean(row.get("CC")),
        "phone_number": _clean(row.get("New Phone #")),
        "status": _clean(row.get("Status")),
        "section": _clean(row.get("Section")),
        "star_shield": _clean(row.get("Star Shield #")),
        "ssid": _clean(row.get("SSID")),
        "victron_id": _clean(row.get("Victron ID")),
        "knox_device_name": _clean(row.get("Knox Device Name")),
        "knox_nickname": _clean(row.get("Knox Nickname")),
        "knox_model": _clean(row.get("Knox Model Name")),
        "imei1": _clean(row.get("New Phone IMEI 1")),
        "imei2": _clean(row.get("New Phone IMEI 2")),
        "azimuth_deg": _azimuth(_clean(row.get("Notes"))),
        "expected_lat": _num(row.get("Lat")),      # tracker = EXPECTED location
        "expected_lon": _num(row.get("Lon")),      # (phone's live position = truth)
        "notes": _clean(row.get("Notes")),
    }
    return {k: v for k, v in doc.items() if v is not None}


def load_csv(path: str) -> dict[str, dict]:
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        rows = list(csv.DictReader(f))
    docs: dict[str, dict] = {}
    for r in rows:
        d = row_to_doc(r)
        if d is None:
            continue
        dev = d["device_id"]
        if dev in docs:
            # duplicate Azure name (e.g. MV75/121 share hardware): prefer the row
            # with an active Knox phone, else keep first — always log it.
            keep = d if (d.get("knox_device_name") and not docs[dev].get("knox_device_name")) else docs[dev]
            print(f"  ! duplicate Azure name {dev}: keeping "
                  f"{keep.get('knox_device_name') or keep.get('site_number')}", file=sys.stderr)
            docs[dev] = keep
        else:
            docs[dev] = d
    return docs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Load Site-Tracker sensor metadata into Cosmos.")
    ap.add_argument("--csv", required=True, help="exported Site Tracker CSV")
    ap.add_argument("--json", default="sensor_meta.snapshot.json", help="JSON snapshot path (gitignored)")
    ap.add_argument("--apply", action="store_true", help="write to Cosmos (default: dry-run)")
    ap.add_argument("--prune", action="store_true", help="delete Cosmos docs not in the CSV")
    args = ap.parse_args(argv)

    docs = load_csv(args.csv)
    print(f"CSV {args.csv}: {len(docs)} sensor-mapped rows")
    for dev, d in sorted(docs.items()):
        print(f"  {dev:8} site={d.get('site_number','—'):5} {d.get('country_code','—'):3} "
              f"status={d.get('status','—'):10} az={d.get('azimuth_deg','—')} "
              f"knox={d.get('knox_device_name','—')}")

    # JSON snapshot (always written — it's the backup/diff artifact, gitignored)
    with open(args.json, "w") as f:
        json.dump({"sensor_meta": [docs[k] for k in sorted(docs)]}, f, indent=2)
    print(f"snapshot -> {args.json}")

    if not args.apply:
        print("\n[dry-run] pass --apply to upsert into Cosmos")
        return 0

    from azure.cosmos import CosmosClient, PartitionKey
    from azure.identity import AzureCliCredential
    db = CosmosClient(COSMOS, credential=AzureCliCredential()).get_database_client(DATABASE)
    cont = db.create_container_if_not_exists(id=CONTAINER, partition_key=PartitionKey(path="/device_id"))
    existing = {d["id"] for d in cont.query_items("SELECT c.id FROM c", enable_cross_partition_query=True)}
    for d in docs.values():
        cont.upsert_item(d)
    print(f"upserted {len(docs)} docs into {DATABASE}/{CONTAINER}")
    stale = existing - set(docs)
    if stale:
        print(f"stale docs no longer in CSV ({len(stale)}): {sorted(stale)}")
        if args.prune:
            for dev in stale:
                cont.delete_item(item=dev, partition_key=dev)
            print(f"pruned {len(stale)}")
        else:
            print("  (left in place; pass --prune to delete)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
