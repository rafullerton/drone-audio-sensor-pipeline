#!/usr/bin/env python3
"""Register public-webcam feeds as real IoT Hub devices.

For each feed in the roster (feeds.py), creates an IoT Hub device identity
``WEBCAM-<SITE>``, tags the twin ``origin=webcam`` (distinct from the Shaw
``argos`` sensors and the ``sim`` fleet), and writes a per-device connection
string the bridge reads in iothub mode.

Requires: az login + the azure-iot CLI extension (auto-installed).

    python register_sensors.py --hub <HUB> --resource-group BattleLabAFTAC
    python register_sensors.py --hub <HUB> --feeds WEBCAM-JACKSON-HOLE
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from webcam_bridge.feeds import FEEDS  # noqa: E402


def sh(cmd: list[str], capture: bool = False) -> str:
    res = subprocess.run(cmd, check=True, text=True, capture_output=capture)
    return (res.stdout or "").strip() if capture else ""


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--hub", required=True)
    p.add_argument("--resource-group", default="BattleLabAFTAC")
    p.add_argument("--feeds", help="comma-separated device-ids (skip = whole roster)")
    p.add_argument("--conn-dir", default=".devices")
    args = p.parse_args()

    if subprocess.run(["az", "extension", "show", "--name", "azure-iot"],
                      capture_output=True).returncode != 0:
        sh(["az", "extension", "add", "--name", "azure-iot"])

    if args.feeds:
        ids = [s.strip() for s in args.feeds.split(",") if s.strip()]
    else:
        ids = list(FEEDS.keys())

    os.makedirs(args.conn_dir, exist_ok=True)
    print(f">> registering {len(ids)} webcam feed(s) in IoT Hub {args.hub} (origin=webcam)")
    for dev in ids:
        if dev not in FEEDS:
            print(f"   !! {dev} not in roster; skipping")
            continue
        subprocess.run(["az", "iot", "hub", "device-identity", "create",
                        "--hub-name", args.hub, "--device-id", dev],
                       capture_output=True)  # idempotent
        sh(["az", "iot", "hub", "device-twin", "update", "--hub-name", args.hub,
            "--device-id", dev, "--tags",
            '{"origin":"webcam","environment":"prod","fleet":"webcam"}'])
        conn = sh(["az", "iot", "hub", "device-identity", "connection-string", "show",
                   "--hub-name", args.hub, "--device-id", dev,
                   "--query", "connectionString", "-o", "tsv"], capture=True)
        with open(os.path.join(args.conn_dir, f"{dev}.conn"), "w") as fh:
            fh.write(conn)
        print(f"   {dev}")

    print(f"\nDone. Connection strings in {args.conn_dir}/")
    print("Run the bridge against IoT Hub:")
    print(f"  WEBCAM_MGMT_MODE=iothub WEBCAM_MGMT_CONN_DIR={args.conn_dir} python -m webcam_bridge.main")
    print("List registered webcam sensors:")
    print(f"  az iot hub query --hub-name {args.hub} \\")
    print("    --query-command \"SELECT deviceId FROM devices WHERE tags.origin='webcam'\"")


if __name__ == "__main__":
    main()
