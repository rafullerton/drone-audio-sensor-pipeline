#!/usr/bin/env python3
"""Stillage — clear landing zips whose audio is provably in the archive.

Stillage is what remains in the still once the spirit has been drawn off: spent
material, removed only after its value is already extracted. A landing zip
becomes exactly that the moment its audio is durable in the archive.

WHY THIS EXISTS RATHER THAN RELYING ON THE DELETE DRAIN
The normal path is: archiver flushes -> publishes the source path to
``gov:archived_sources`` -> the dispatcher pops it and deletes the zip. That path
leaks, structurally and by design:

  * it LPOPs the name BEFORE attempting the delete, and a transient blob fault is
    only logged ("wasteful, never lossy"). The name is gone; nothing remembers
    the zip again.
  * anything that archives WITHOUT going through the archiver's flush -- an
    operator rebuild, a local batch backfill -- never publishes a name at all.
  * nothing else ever revisits a binned prefix. The dispatcher lists only the
    container root, so an orphan is invisible forever.

Measured 2026-08-12: 90,373 zips across 443 device-hours were archived and
orphaned this way. Nothing in the system would ever have noticed them.

THE PROOF
A bin ``<Y>/<M>/<D>/<H>/<sensor>/`` is cleared only when audio_catalog reports at
least as many bursts for that device-hour as there are zips in the bin:

    sum(burst_count over that device-hour's windows) >= zips in the bin

One gov zip carries exactly one burst, so this is an exact identity check, not a
duration heuristic. It cannot be fooled by a station whose interval length
differs from its neighbours, nor by a partially filled window.

SAFETY
  * proof is re-computed from LIVE catalog state on every run, immediately before
    deleting -- never from a cached or prior decision
  * a GRACE period leaves recent hours alone, because a window boundary is not
    the end of arrivals: stations have been observed still filling an hour hours
    after it closed
  * a bin holding MORE zips than the catalog can account for is KEPT and
    reported, never guessed at -- short means something is still missing, and the
    zips are the only way to recover it
  * dry run by default; --go is required to delete anything

    python stillage.py                 # report only
    python stillage.py --go
    python stillage.py --go --grace-hours 6
"""
from __future__ import annotations

import argparse
import collections
import os
import sys
import time

os.environ.setdefault("AZURE_AUTHORITY_HOST", "https://login.microsoftonline.us")

ACCOUNT = os.environ.get("STILLAGE_ACCOUNT", "govinboundmchmr")
CONTAINER = os.environ.get("STILLAGE_CONTAINER", "inbound")
COSMOS = os.environ.get(
    "STILLAGE_COSMOS",
    "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/")
DATABASE = os.environ.get("STILLAGE_DATABASE", "drone")
CATALOG = os.environ.get("STILLAGE_CATALOG", "audio_catalog")
DEFAULT_GRACE_HOURS = int(os.environ.get("STILLAGE_GRACE_HOURS", "3"))

# <Y>/<M>/<D>/<H>/<sensor>/<file>
import re  # noqa: E402

BIN_RE = re.compile(r"^(\d{4})/(\d{2})/(\d{2})/(\d{2})/([A-Za-z0-9_-]+)/")


def archived_bursts() -> collections.Counter:
    """(device, 'Y/M/D/H') -> bursts archived across that hour's windows.

    Windows are rolled up to the clock hour because the archive partitions by
    quarter-hour post-cutover and by hour before it; the bin is hour-granular
    either way.
    """
    from azure.cosmos import CosmosClient
    from azure.identity import DefaultAzureCredential
    container = (CosmosClient(COSMOS, credential=DefaultAzureCredential())
                 .get_database_client(DATABASE).get_container_client(CATALOG))
    out: collections.Counter = collections.Counter()
    for row in container.query_items(
            query="SELECT c.device_id, c.hour, c.burst_count FROM c",
            enable_cross_partition_query=True):
        device, hour = row.get("device_id"), row.get("hour")
        if device and hour:
            out[(device, str(hour)[:13])] += int(row.get("burst_count") or 0)
    return out


def _container_client():
    import subprocess

    from azure.storage.blob import BlobServiceClient
    key = subprocess.check_output(
        ["az", "storage", "account", "keys", "list", "-g", "BattleLabAFTAC",
         "-n", ACCOUNT, "--query", "[0].value", "-o", "tsv"], text=True).strip()
    return BlobServiceClient(
        f"https://{ACCOUNT}.blob.core.usgovcloudapi.net",
        credential=key).get_container_client(CONTAINER)


def bins(container) -> dict[tuple[str, str], list[str]]:
    out: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    for blob in container.list_blobs(name_starts_with="20"):   # date-partitioned only
        m = BIN_RE.match(blob.name)
        if m:
            y, mo, d, h, device = m.groups()
            out[(device, f"{y}/{mo}/{d}/{h}")].append(blob.name)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--go", action="store_true", help="actually delete")
    ap.add_argument("--grace-hours", type=int, default=DEFAULT_GRACE_HOURS,
                    help="leave device-hours younger than this alone")
    ap.add_argument("--device", help="restrict to one device")
    args = ap.parse_args()

    t0 = time.time()
    archived = archived_bursts()
    print(f"catalog: {len(archived):,} device-hours ({time.time()-t0:.0f}s)", flush=True)

    container = _container_client()
    found = bins(container)
    if args.device:
        found = {k: v for k, v in found.items() if k[0] == args.device}
    print(f"bins: {len(found):,} device-hours, "
          f"{sum(len(v) for v in found.values()):,} zips", flush=True)

    now = time.time()
    ready: list[tuple[tuple[str, str], list[str]]] = []
    short: list[tuple[tuple[str, str], int, int]] = []
    held = 0
    for key, names in sorted(found.items()):
        _device, hour = key
        y, mo, d, h = hour.split("/")
        hour_end = time.mktime(time.strptime(f"{y}-{mo}-{d} {h}", "%Y-%m-%d %H")) + 3600
        if now < hour_end + args.grace_hours * 3600:
            held += 1                       # still inside the grace window
            continue
        got = archived.get(key, 0)
        if got >= len(names):
            ready.append((key, names))
        else:
            short.append((key, len(names), got))

    print(f"\n  clear (provably archived) : {len(ready):,} bins "
          f"({sum(len(n) for _k, n in ready):,} zips)")
    print(f"  held (inside grace)       : {held:,}")
    print(f"  SHORT -- kept, not cleared: {len(short):,}")
    for (device, hour), zips, got in short[:10]:
        print(f"     {device}/{hour}  zips={zips} archived={got} (short {zips-got})")
    if len(short) > 10:
        print(f"     ... and {len(short)-10} more")

    if not args.go:
        for (device, hour), names in ready[:5]:
            print(f"    would clear {device}/{hour}  {len(names)} zips")
        print("\n  dry run; re-run with --go")
        return 0

    deleted = failed = 0
    for (device, hour), names in ready:
        for name in names:
            try:
                container.delete_blob(name)
                deleted += 1
            except Exception as e:  # noqa: BLE001
                if "BlobNotFound" in str(e):
                    continue            # already gone: the drain beat us to it
                failed += 1
                if failed <= 5:
                    print(f"    FAIL {name}: {e}", flush=True)
        if deleted % 20000 < len(names):
            print(f"    cleared {deleted:,}/{sum(len(n) for _k, n in ready):,}",
                  flush=True)
    print(f"\nSTILLAGE CLEARED {deleted:,} zips across {len(ready):,} bins, "
          f"failed {failed:,}, in {(time.time()-t0)/60:.1f}m")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
