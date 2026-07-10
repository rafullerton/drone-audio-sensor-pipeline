"""Replay CLI — run the fusion engine over a batch of detection records and emit
tracks as GeoJSON. This is how we validate the engine on historical data without
touching production: export detections (Cosmos/Redis) to JSON, point this at it.

  python -m tracker.replay --detections dets.json [--topology topo.json] \
      [--site Patrick] [--geojson out.geojson]

detections.json : list of detection dicts (device_id, lat, lon, captured_ms/…,
                  ae_peak, validator, id). Same shape as the store's records.
topology.json   : optional SiteTopology dict (sensors[], protected_lat/lon).
"""

from __future__ import annotations

import argparse
import json
import sys

from .config import TrackerConfig
from .fuse import fuse
from .topology import SiteTopology


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Replay detections through the tracker.")
    ap.add_argument("--detections", required=True, help="JSON list of detection records")
    ap.add_argument("--topology", help="JSON SiteTopology (optional)")
    ap.add_argument("--site", default="", help="site label for the output")
    ap.add_argument("--geojson", help="write a GeoJSON FeatureCollection here")
    args = ap.parse_args(argv)

    with open(args.detections) as f:
        dets = json.load(f)
    if isinstance(dets, dict) and "detections" in dets:
        dets = dets["detections"]

    topo = None
    if args.topology:
        with open(args.topology) as f:
            topo = SiteTopology.from_dict(json.load(f))

    tracks = fuse(dets, topo=topo, cfg=TrackerConfig(), site=args.site)

    print(f"detections={len(dets)}  tracks={len(tracks)}", file=sys.stderr)
    for t in tracks:
        print(f"  {t.track_id}  class={t.cls}  conf={t.confidence:.2f}  "
              f"sensors={t.n_sensors} fences={t.fences_crossed}  "
              f"speed={t.speed_mps:.1f} m/s  head={t.heading_deg:.0f}°  "
              f"straight={t.features.get('straightness')}", file=sys.stderr)

    fc = {"type": "FeatureCollection", "features": [t.to_geojson() for t in tracks]}
    if args.geojson:
        with open(args.geojson, "w") as f:
            json.dump(fc, f, indent=2)
        print(f"wrote {args.geojson}", file=sys.stderr)
    else:
        json.dump(fc, sys.stdout, indent=2)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
