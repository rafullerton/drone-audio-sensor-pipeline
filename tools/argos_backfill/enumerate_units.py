#!/usr/bin/env python3
"""Print the work-list of units to migrate, one per line: "<station> <YYYY/MM/DD>"
(or "<station> <YYYY/MM/DD> <HH>" when SEGMENT=hourly). The orchestrator pipes
this into a parallel fan-out of migrate_unit.py.

This is a pure cartesian product of stations x dates in the range — it does NOT
scan GCS, so it's instant. Units with no clips are handled (skipped) by the
migrate step, so over-generating is harmless and keeps the run resumable.

Stations: from --stations / STATIONS env (comma/space list), else auto-discover
by listing one level of the source prefix in GCS.

Usage:
  enumerate_units.py --start 2026/04/01 --end 2026/06/06 [--stations SH000,SH002]
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import sys


def discover_stations() -> list[str]:
    from google.cloud import storage as gcs
    bucket = os.environ.get("SRC_BUCKET", "aftac-argos-dataflow-unzipped")
    prefix = os.environ.get("SRC_PREFIX", "ensco/SH").rstrip("/") + "/"
    client = gcs.Client()
    it = client.list_blobs(bucket, prefix=prefix, delimiter="/")
    list(it)  # populate prefixes
    return sorted(p[len(prefix):].strip("/") for p in it.prefixes)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--start", required=True, help="YYYY/MM/DD inclusive")
    p.add_argument("--end", required=True, help="YYYY/MM/DD inclusive")
    p.add_argument("--stations", default=os.environ.get("STATIONS", ""))
    a = p.parse_args(argv)

    stations = [s for s in a.stations.replace(",", " ").split() if s] or discover_stations()
    if not stations:
        print("no stations", file=sys.stderr); sys.exit(2)

    d0 = dt.datetime.strptime(a.start, "%Y/%m/%d").date()
    d1 = dt.datetime.strptime(a.end, "%Y/%m/%d").date()
    hourly = os.environ.get("SEGMENT", "daily") == "hourly"
    d = d0
    while d <= d1:
        ds = d.strftime("%Y/%m/%d")
        for s in stations:
            if hourly:
                for h in range(24):
                    print(f"{s} {ds} {h:02d}")
            else:
                print(f"{s} {ds}")
        d += dt.timedelta(days=1)


if __name__ == "__main__":
    main()
