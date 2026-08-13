#!/usr/bin/env python3
"""End-to-end: enroll a sensor, read its config, then send a SoH + one audio burst.

    # from sensor-sdk/
    python examples/enroll_and_stream.py \
        --url https://drone-audio-ingest.<region>.usgovcloudapi.us \
        --key device.pem \
        --otp <device-bound-otp>          # optional: omit to land in the approval queue
        --audio burst.flac                # optional: a 5 s 16 kHz mono FLAC to upload

Re-run with the SAME --key to keep the SAME identity (a new key = a new sensor).
"""
from __future__ import annotations

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sensor_client import SensorClient, DEFAULT_INGEST_URL  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=DEFAULT_INGEST_URL,
                    help="ingest base URL (default: program Azure US-Gov ingest)")
    ap.add_argument("--key", default="device.pem", help="device private-key PEM (created if absent)")
    ap.add_argument("--otp", default=os.environ.get("SENSOR_OTP", ""), help="device-bound OTP (auto-accept)")
    ap.add_argument("--audio", default="", help="path to a FLAC burst to upload (optional)")
    ap.add_argument("--model", default="reference-sensor")
    ap.add_argument("--app-version", default="sdk-1.0")
    # Which software family this is — shown next to the version on the operator's
    # approval page. Bonded phones send "bonded", Gauger monitors "gauger", the Pi
    # kit "pi-kit". Name yours so a pending entry is not an anonymous key.
    ap.add_argument("--monitor-type", default="reference-sdk")
    args = ap.parse_args()

    c = SensorClient(args.url, key_path=args.key)
    print(f"kid (stable identity): {c.kid}")

    # 1) ENROLL --------------------------------------------------------------
    status, device_id = c.enroll(otp=args.otp or None, model=args.model,
                                 app_version=args.app_version,
                                 monitor_type=args.monitor_type)
    print(f"enroll -> status={status} device_id={device_id or '(unassigned)'}")
    if status == "pending":
        print("no OTP: queued for operator approval — waiting until active…")
        device_id = c.wait_until_active(interval_s=15, timeout_s=1800)
        print(f"approved -> device_id={device_id}")
    elif status == "rejected":
        print("enrollment REJECTED (OTP incident). Get a fresh OTP and retry.")
        return 1

    # 2) CONFIG --------------------------------------------------------------
    cfg = c.get_config()
    print(f"config -> capture_enabled={cfg.get('capture_enabled')} "
          f"soh_interval_s={cfg.get('soh_interval_s')} config_version={cfg.get('config_version')}")

    # 3) SoH heartbeat -------------------------------------------------------
    soh = c.send_soh({
        "appVersion": args.app_version,
        "batteryPercent": 87,
        "networkType": "wifi",
        "locationStatus": "ok",
        "latitude": 28.5, "longitude": -80.6,
    })
    print(f"soh -> {soh}")

    # 4) One audio BURST (raw body + signed metadata) ------------------------
    if not cfg.get("capture_enabled", True):
        print("capture_enabled=false in config — skipping burst upload.")
        return 0
    if args.audio:
        audio = open(args.audio, "rb").read()
    else:
        audio = b"FLAC\x00PLACEHOLDER-not-real-audio"  # replace with real FLAC in production
        print("NOTE: no --audio given; sending a placeholder body. Real sensors send FLAC.")
    boot_id = f"boot-{int(time.time())}"
    resp = c.send_burst(
        audio, sequence=0, captured_ms=int(time.time() * 1000),
        boot_id=boot_id, message_id=f"{boot_id}-0",
        sample_rate=16000, duration_ms=5000, codec="flac",
        latitude=28.5, longitude=-80.6,
    )
    print(f"burst -> {resp}")   # {'id': '<stream-id>', 'bytes': N, 'verified': True}
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
