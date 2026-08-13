#!/usr/bin/env python3
"""LoRa -> pipeline gateway.

Runs on a Pi that HAS IP connectivity and a LoRa HAT. It listens for the compact
beacons emitted by disconnected sensors (`lora_link.pack_soh` / `pack_detection`)
and forwards them into the pipeline over the normal signed HTTPS API.

    python3 lora_gateway.py --config /etc/drone-sensor/gateway.toml

WHY A GATEWAY IS REQUIRED: the pipeline authenticates every message by an ES256
signature over the payload, and a 64-byte signature plus a JWS envelope does not
fit in a LoRa beacon that is itself only ~20 bytes. So the radio hop is
unauthenticated by design, and the gateway is the trust boundary — it re-signs
what it heard with ITS OWN device key and forwards it.

Read that carefully: a forwarded beacon is attested by the gateway, not by the
sensor that sent it. Anyone within radio range can transmit a well-formed frame.
Treat LoRa-sourced telemetry as advisory — good for "is my remote node alive",
not as an authenticated detection. The forwarded SoH is therefore tagged
`transport: "lora"` and `sourceAuthenticated: false` so a consumer can tell the
difference downstream. If you need authenticated remote detections, the sensor
needs an IP path, or the frame budget needs to grow enough to carry a signature
(a truncated 32-byte HMAC against a pre-shared per-node key is the usual
compromise, and is not implemented here).

Each remote node is mapped to its own pipeline device_id via the config's
`[nodes]` table, so remote sensors stay distinguishable in the admin.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import lora_link
from sensor_client import DEFAULT_INGEST_URL, SensorClient  # noqa: E402

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib            # type: ignore

LOG = logging.getLogger("lora-gateway")
APP_VERSION = "pi-lora-gateway-1.0.0"


def main() -> int:
    ap = argparse.ArgumentParser(description="Forward LoRa sensor beacons to the pipeline")
    ap.add_argument("--config", default="/etc/drone-sensor/gateway.toml")
    ap.add_argument("--url", default="")
    ap.add_argument("--key", default="/var/lib/drone-sensor/gateway.pem")
    ap.add_argument("--otp", default=os.environ.get("SENSOR_OTP", ""))
    ap.add_argument("--frequency", type=int, default=lora_link.BAND_US915)
    ap.add_argument("--sf", type=int, default=9)
    ap.add_argument("--print-only", action="store_true",
                    help="decode and print beacons without forwarding (bench test)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    cfg: dict = {}
    if os.path.isfile(args.config):
        with open(args.config, "rb") as fh:
            cfg = tomllib.load(fh)
    nodes = {int(k): v for k, v in (cfg.get("nodes") or {}).items()}

    radio = lora_link.Sx127x(
        frequency_hz=cfg.get("lora_frequency_hz", args.frequency),
        spreading_factor=cfg.get("lora_spreading_factor", args.sf))
    radio.open()
    LOG.info("listening on %.3f MHz SF%d", radio.frequency_hz / 1e6, radio.sf)

    client = None
    if not args.print_only:
        client = SensorClient(cfg.get("ingest_url", args.url) or DEFAULT_INGEST_URL,
                              key_path=args.key)
        status, device_id = client.enroll(otp=args.otp or None,
                                          model="raspberrypi-lora-gateway",
                                          app_version=APP_VERSION)
        LOG.info("gateway enroll -> %s %s", status, device_id or "(unassigned)")
        if status == "pending":
            device_id = client.wait_until_active(interval_s=20, timeout_s=86400)
            LOG.info("gateway approved -> %s", device_id)

    heard: dict[int, float] = {}
    try:
        while True:
            frame = radio.receive(timeout_s=60)
            if frame is None:
                continue
            decoded = lora_link.unpack(frame)
            if decoded is None:
                LOG.debug("ignoring %d B non-sideband frame", len(frame))
                continue
            node = decoded.get("nodeId")
            decoded["loraRssiDbm"] = radio.last_rssi_dbm
            decoded["loraSnrDb"] = radio.last_snr_db
            decoded["sourceAuthenticated"] = False      # see the module docstring
            decoded["gatewayReceivedMs"] = int(time.time() * 1000)
            heard[node] = time.time()
            LOG.info("node=%s %s rssi=%s snr=%s", node, decoded.get("type"),
                     radio.last_rssi_dbm, radio.last_snr_db)

            if args.print_only or client is None:
                print(json.dumps(decoded, sort_keys=True))
                continue

            mapped = nodes.get(node)
            if not mapped:
                LOG.warning("node %s not in [nodes] config — forwarding under the "
                            "gateway's own id; add a mapping to keep it distinct", node)
            payload = {k: v for k, v in decoded.items() if k not in ("type",)}
            payload["remoteNodeId"] = node
            if mapped:
                payload["remoteDeviceId"] = mapped
            try:
                if decoded["type"] == "soh":
                    client.send_soh(payload)
                else:
                    # A detection beacon has no audio behind it on this path; it is
                    # reported as SoH-adjacent telemetry rather than posted to
                    # /v1/detections, which expects an authenticated device decision.
                    payload["loraDetection"] = True
                    client.send_soh(payload)
            except Exception as exc:
                LOG.warning("forward failed: %s", exc)
    except KeyboardInterrupt:
        pass
    finally:
        radio.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
