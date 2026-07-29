#!/usr/bin/env python3
"""Push a GANON config/template bank to edge phones (Bonded 4.1+).

The Phase 3 counterpart to ota_push.py, using the SAME per-device signed-config
mechanism: write `device_config[<device>].ganon` so the phone's ConfigPoller
picks it up (version-gated) and the edge detector reloads. A NEW template bank
(a .npz not baked into the APK) is uploaded per-device to a blob with a
short-lived read SAS — exactly like the OTA APK path — and the phone downloads it
to a content-addressed cache, sha256-verifies, and reloads with a baked-in
fallback if anything fails.

Two shapes:
  - CONFIG-ONLY (no --template): switch which BAKED detection config the phone
    runs (must already be inside the bundled ganon_pkg), e.g. a looser/tighter
    cascade. No blob upload.
  - TEMPLATE PUSH (--template drone_x.npz): upload a new template bank + point the
    phone at it.

`config_version` MUST increase each push (the phone acts only on an increase).

Safe by default: prints the plan; --apply to execute.

    # config-only: point 3 phones at a baked cascade, bump to v5
    scripts/ganon_push.py 5 --detection-config cascade_shaw_drone_8.2WAV_s1_0.5.json \
        PATRICK-006 PATRICK-009 --apply

    # template push: ship a new bank + config to one phone, v6
    scripts/ganon_push.py 6 --template templates_drones_dji.npz \
        --detection-config cascade_SF_drone_8.2WAV_stage10.0_stage20.0.json \
        PATRICK-006 --apply
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import os
import subprocess
import sys

RG = os.environ.get("SENSOR_RG", "BattleLabAFTAC")
STORAGE = os.environ.get("SENSOR_STORAGE", "droneaudioarchmchmr")
# Reuse the apks container (already private + SAS-gated by ota_push lock-apks);
# GANON template blobs live under the ganon/ prefix, per-device.
APKS_CONTAINER = os.environ.get("SENSOR_APKS_CONTAINER", "apks")
BLOB_SUFFIX = os.environ.get("SENSOR_BLOB_SUFFIX", "core.usgovcloudapi.net")
DEFAULT_SAS_HOURS = int(os.environ.get("SENSOR_OTA_SAS_HOURS", "168"))  # 7 days
COSMOS_ENDPOINT = "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/"


def az(*args, check=True):
    r = subprocess.run(["az", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"az {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def storage_key() -> str:
    return az("storage", "account", "keys", "list", "-g", RG, "-n", STORAGE,
              "--query", "[0].value", "-o", "tsv")


def write_device_config_ganon(dev, ganon, storage_key_val):
    """Upsert the `ganon` descriptor into the Cosmos device_config doc (signed-config
    path). The phone reads it Azure-signed via /v1/device-config. az-CLI auth."""
    from azure.cosmos import CosmosClient
    from azure.identity import AzureCliCredential
    c = CosmosClient(COSMOS_ENDPOINT, credential=AzureCliCredential())
    cont = c.get_database_client("drone").get_container_client("device_config")
    try:
        doc = cont.read_item(dev, partition_key=dev)
    except Exception:  # noqa: BLE001 — no doc yet
        doc = {"id": dev, "device_id": dev, "config_version": 0}
    doc["ganon"] = ganon
    doc["config_version"] = int(doc.get("config_version", 0)) + 1
    cont.upsert_item(doc)


def cmd_push(args):
    if args.version <= 0:
        sys.exit("config_version must be >= 1 (the phone acts only on an increase)")
    template_name = None
    sha = None
    if args.template:
        if not os.path.isfile(args.template):
            sys.exit(f"template not found: {args.template}")
        template_name = os.path.basename(args.template)
        sha = hashlib.sha256(open(args.template, "rb").read()).hexdigest()
    else:
        # config-only: the phone uses a baked template bank (its current one) unless
        # you also name one that's already bundled.
        template_name = args.template_bank or ""

    expiry = (datetime.datetime.now(datetime.timezone.utc)
              + datetime.timedelta(hours=args.sas_hours)).strftime("%Y-%m-%dT%H:%MZ")
    print(f"ganon push v{args.version}: detection_config={args.detection_config!r} "
          f"template={template_name!r}{'' if not sha else f' sha256={sha[:16]}…'}")
    if args.template:
        print(f"  SAS TTL: {args.sas_hours}h (expires {expiry}) — PER-DEVICE blob + SAS")
    if not args.apply:
        for dev in args.devices:
            what = f"set device_config.ganon (v{args.version})"
            if args.template:
                what = f"upload {template_name}->ganon/{dev}/; mint SAS; " + what
            print(f"  [dry-run] {dev}: {what}")
        return

    key = storage_key() if args.template else None
    for dev in args.devices:
        ganon = {
            "config_version": int(args.version),
            "detection_config": args.detection_config,
        }
        if template_name:
            ganon["template_bank"] = template_name
        if args.template:
            # PER-DEVICE blob + SAS (deterministic service SAS => distinct blobs are
            # what make tokens per-device; revoke one by deleting its blob).
            blob = f"ganon/{dev}/{template_name}"
            az("storage", "blob", "upload", "-c", APKS_CONTAINER, "-n", blob, "-f", args.template,
               "--overwrite", "--account-name", STORAGE, "--account-key", key, "--no-progress")
            token = az("storage", "blob", "generate-sas", "-c", APKS_CONTAINER, "-n", blob,
                       "--permissions", "r", "--expiry", expiry, "--https-only",
                       "--account-name", STORAGE, "--account-key", key, "-o", "tsv")
            # Hand-built URL — never --full-uri (it %2F-encodes the path -> 400).
            url = f"https://{STORAGE}.blob.{BLOB_SUFFIX}/{APKS_CONTAINER}/{blob}?{token}"
            ganon["templates_blob"] = {"url": url, "sha256": sha}
        try:
            write_device_config_ganon(dev, ganon, key)
            print(f"  set device_config.ganon on {dev} (v{args.version})")
        except Exception as exc:  # noqa: BLE001
            print(f"  WARN device_config.ganon write failed for {dev}: {exc}")
    print(f"  done — ConfigPoller applies on next poll (~2 min); phone reloads with "
          f"baked-in fallback if the push fails to load.")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="execute (default: dry-run)")
    p.add_argument("version", type=int, help="ganon config_version (MUST increase per push)")
    p.add_argument("devices", nargs="+")
    p.add_argument("--detection-config", required=True,
                   help="GANON cascade/detection config filename the phone should run")
    p.add_argument("--template", default="",
                   help="NEW template bank .npz to upload (omit to use a baked bank)")
    p.add_argument("--template-bank", default="",
                   help="name of an ALREADY-BAKED template bank to select (config-only push)")
    p.add_argument("--sas-hours", type=int, default=DEFAULT_SAS_HOURS)
    p.set_defaults(func=cmd_push)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
