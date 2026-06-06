#!/usr/bin/env python3
"""Register Shaw (Argos SH-series) sensors as real IoT Hub devices.

Discovers the SH stations (from QST, or the bundled roster with --roster),
creates an IoT Hub device identity ``ARGOS-SHAW-SH###`` for each, tags the twin
``origin=argos`` (distinct from the sim fleet), and writes per-device connection
strings the bridge reads in iothub mode.

Requires: az login + the azure-iot CLI extension (auto-installed).

    python register_sensors.py --hub <HUB> --resource-group BattleLabAFTAC
    python register_sensors.py --hub <HUB> --roster --stations SH002,SH006
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from shaw_bridge.locations import STATIONS, device_id_for  # noqa: E402


def sh(cmd: list[str], capture: bool = False) -> str:
    res = subprocess.run(cmd, check=True, text=True,
                         capture_output=capture)
    return (res.stdout or "").strip() if capture else ""


def resolve_stations(args) -> list[str]:
    if args.stations:
        return [s.strip().upper() for s in args.stations.split(",") if s.strip()]
    if args.roster:
        return sorted(STATIONS.keys())
    # discover from QST
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
    from shaw_bridge.config import QstConfig
    from shaw_bridge.qst import QstClient
    cfg = QstConfig()
    if not all([cfg.kc_url, cfg.realm, cfg.client_id, cfg.client_secret]):
        sys.exit("QST creds missing; use --roster or set QST_* env (see .env.example).")
    return QstClient(cfg).list_stations()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--hub", required=True)
    p.add_argument("--resource-group", default="BattleLabAFTAC")
    p.add_argument("--stations", help="comma-separated SH ids (skip discovery)")
    p.add_argument("--roster", action="store_true", help="use the bundled roster, not QST")
    p.add_argument("--conn-dir", default=".devices")
    args = p.parse_args()

    if subprocess.run(["az", "extension", "show", "--name", "azure-iot"],
                      capture_output=True).returncode != 0:
        sh(["az", "extension", "add", "--name", "azure-iot"])

    stations = resolve_stations(args)
    os.makedirs(args.conn_dir, exist_ok=True)
    print(f">> registering {len(stations)} Shaw sensors in IoT Hub {args.hub} (origin=argos)")
    for short in stations:
        dev = device_id_for(short)
        subprocess.run(["az", "iot", "hub", "device-identity", "create",
                        "--hub-name", args.hub, "--device-id", dev],
                       capture_output=True)  # idempotent
        sh(["az", "iot", "hub", "device-twin", "update", "--hub-name", args.hub,
            "--device-id", dev, "--tags",
            '{"origin":"argos","environment":"prod","fleet":"shaw"}'])
        conn = sh(["az", "iot", "hub", "device-identity", "connection-string", "show",
                   "--hub-name", args.hub, "--device-id", dev,
                   "--query", "connectionString", "-o", "tsv"], capture=True)
        with open(os.path.join(args.conn_dir, f"{dev}.conn"), "w") as fh:
            fh.write(conn)
        print(f"   {dev}")

    print(f"\nDone. Connection strings in {args.conn_dir}/")
    print("Run the bridge against IoT Hub:")
    print(f"  SHAW_MGMT_MODE=iothub SHAW_MGMT_CONN_DIR={args.conn_dir} python -m shaw_bridge.main")
    print(f"List registered argos sensors:")
    print(f"  az iot hub query --hub-name {args.hub} \\")
    print("    --query-command \"SELECT deviceId FROM devices WHERE tags.origin='argos'\"")


if __name__ == "__main__":
    main()
