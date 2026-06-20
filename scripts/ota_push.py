#!/usr/bin/env python3
"""OTA push for the custom IoT-Hub OTA path — with SAS hygiene baked in.

This is the deploy tool for the *current* OTA mechanism: upload the APK to the
`apks` blob, mint a **short-lived** read SAS, and set the device twin
`desired.ota` descriptor (versionCode + versionName + url + sha256). It bakes in
the two lessons from the manual rollout:
  - **SHORT SAS TTL** (default 7 days, was a 90-day SAS sitting in the twin) so a
    twin-readable bearer URL doesn't linger. Re-push to re-mint.
  - **Hand-built URL** (`…/apks/<device>/app-X.apk?<token>`) — NEVER `az
    --full-uri`, which %2F-encodes the path and 400s.
  - **PER-DEVICE blob + SAS:** each phone gets its own blob path
    (`apks/<device>/app-X.apk`) and its own SAS, so no two phones share an OTA
    credential. (A plain service SAS is deterministic — same blob+perms+expiry+key
    => identical token — so distinct *blobs* are what make the tokens per-phone.)
    Revoke one phone's OTA with `revoke-ota <device>` (deletes only its blobs);
    others are untouched. Scales (no stored-access-policy 5-per-container limit).

`lock-apks` makes the `apks` container private (no anonymous access) — the SAS
is the only way in. `revoke-ota <device>` deletes a single device's OTA blob(s).

KNOX PORT NOTE: this whole path (IoT-Hub twin descriptor + blob SAS) is the
*custom* OTA. Under Samsung Knox the fleet would use **Knox E-FOTA / Knox Manage
managed-app deployment** instead — no SAS, no twin descriptor. When porting,
this script is replaced by the Knox deployment call; the APK build is unchanged.

Safe by default: prints the plan; `--apply` to execute.

    scripts/ota_push.py lock-apks --apply
    scripts/ota_push.py push <apk> 18 "Gen 3.18" PHONE-PATRICK-003 PHONE-PATRICK-004 --apply
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import subprocess
import sys

RG = os.environ.get("SENSOR_RG", "BattleLabAFTAC")
STORAGE = os.environ.get("SENSOR_STORAGE", "droneaudioarchmchmr")
APKS_CONTAINER = os.environ.get("SENSOR_APKS_CONTAINER", "apks")
IOT_HUB = os.environ.get("SENSOR_IOT_HUB", "drone-audio-hub-mchmr")
BLOB_SUFFIX = os.environ.get("SENSOR_BLOB_SUFFIX", "core.usgovcloudapi.net")
DEFAULT_SAS_HOURS = int(os.environ.get("SENSOR_OTA_SAS_HOURS", "168"))  # 7 days


def az(*args, check=True):
    r = subprocess.run(["az", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"az {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def storage_key() -> str:
    return az("storage", "account", "keys", "list", "-g", RG, "-n", STORAGE,
              "--query", "[0].value", "-o", "tsv")


def cmd_lock_apks(args):
    if not args.apply:
        print(f"  [dry-run] would set container '{APKS_CONTAINER}' public-access=off (private)")
        return
    key = storage_key()
    az("storage", "container", "set-permission", "--name", APKS_CONTAINER,
       "--public-access", "off", "--account-name", STORAGE, "--account-key", key)
    print(f"  apks container '{APKS_CONTAINER}' set private (no anonymous access)")


def cmd_push(args):
    apk = args.apk
    if not os.path.isfile(apk):
        sys.exit(f"APK not found: {apk}")
    sha = hashlib.sha256(open(apk, "rb").read()).hexdigest()
    base = f"app-{args.version_name.split()[-1]}.apk" if " " in args.version_name else f"app-{args.version_code}.apk"
    base = args.blob_name or base
    expiry = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=args.sas_hours)).strftime("%Y-%m-%dT%H:%MZ")
    print(f"push {base}: versionCode={args.version_code} '{args.version_name}' sha256={sha[:16]}…")
    print(f"  SAS TTL: {args.sas_hours}h (expires {expiry})  —  PER-DEVICE blob + SAS")
    if not args.apply:
        for dev in args.devices:
            print(f"  [dry-run] {dev}: upload {apk}->{dev}/{base}; mint {args.sas_hours}h per-device SAS; set twin desired.ota")
        return
    key = storage_key()
    # PER-DEVICE blob + SAS: each phone gets its own blob path
    # (apks/<device>/app-<vc>.apk) and its own SAS. A plain service SAS is
    # deterministic (same blob+perms+expiry+key => identical token), so distinct
    # blobs are what make the tokens genuinely per-phone — and a phone's OTA
    # access is revoked independently by deleting ITS blob (see `revoke-ota`),
    # with no shared credential and no stored-access-policy 5-per-container limit.
    for dev in args.devices:
        blob = f"{dev}/{base}"
        az("storage", "blob", "upload", "-c", APKS_CONTAINER, "-n", blob, "-f", apk,
           "--overwrite", "--account-name", STORAGE, "--account-key", key, "--no-progress")
        token = az("storage", "blob", "generate-sas", "-c", APKS_CONTAINER, "-n", blob,
                   "--permissions", "r", "--expiry", expiry, "--https-only",
                   "--account-name", STORAGE, "--account-key", key, "-o", "tsv")
        # Hand-built URL — never --full-uri (it %2F-encodes the path -> 400).
        url = f"https://{STORAGE}.blob.{BLOB_SUFFIX}/{APKS_CONTAINER}/{blob}?{token}"
        # SIGNED-CONFIG OTA (the IoT-free path, post-cutover): write the descriptor
        # to the Cosmos device_config doc — the phone reads it Azure-signed via
        # /v1/device-config and version-gates + sha256-verifies. This is what
        # actually reaches an IoT-free phone.
        try:
            write_device_config_ota(dev, args.version_code, url, sha)
            print(f"  set device_config.ota on {dev} (signed-config OTA path)")
        except Exception as exc:  # noqa: BLE001
            print(f"  WARN device_config.ota write failed for {dev}: {exc}")
        # Legacy IoT twin desired.ota — for any device still on the IoT plane.
        if not args.no_iot:
            desired = json.dumps({"ota": {"versionCode": args.version_code,
                                          "versionName": args.version_name, "url": url, "sha256": sha}})
            az("iot", "hub", "device-twin", "update", "-n", IOT_HUB, "-d", dev,
               "--desired", desired, check=False)
            print(f"  set desired.ota on {dev} (legacy IoT twin)")
    print(f"  done — per-device SAS, all expire {expiry}")


COSMOS_ENDPOINT = "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/"


def write_device_config_ota(dev, version_code, url, sha):
    """Upsert the OTA descriptor into the Cosmos device_config doc (signed-config
    OTA path). Uses az-CLI auth (data-plane Cosmos)."""
    from azure.cosmos import CosmosClient
    from azure.identity import AzureCliCredential
    c = CosmosClient(COSMOS_ENDPOINT, credential=AzureCliCredential())
    cont = c.get_database_client("drone").get_container_client("device_config")
    try:
        doc = cont.read_item(dev, partition_key=dev)
    except Exception:  # noqa: BLE001
        doc = {"id": dev, "device_id": dev, "config_version": 0}
    doc["ota"] = {"version_code": int(version_code), "url": url, "sha256": sha}
    doc["config_version"] = int(doc.get("config_version", 0)) + 1
    cont.upsert_item(doc)


def cmd_revoke_ota(args):
    """Revoke ONE device's OTA access by deleting its per-device blob(s). Other
    phones (their own blobs) are unaffected. The phone keeps running on its
    installed build; it just can't download until a fresh per-device push."""
    dev = args.device
    if not args.apply:
        print(f"  [dry-run] would delete OTA blobs under {APKS_CONTAINER}/{dev}/ (revokes {dev}'s OTA only)")
        return
    key = storage_key()
    names = az("storage", "blob", "list", "-c", APKS_CONTAINER, "--prefix", f"{dev}/",
               "--account-name", STORAGE, "--account-key", key,
               "--query", "[].name", "-o", "tsv").split()
    if not names:
        print(f"  no OTA blobs under {dev}/ (nothing to revoke)")
        return
    for n in names:
        az("storage", "blob", "delete", "-c", APKS_CONTAINER, "-n", n,
           "--account-name", STORAGE, "--account-key", key)
        print(f"  deleted {n}")
    print(f"  {dev} OTA access revoked ({len(names)} blob(s)); re-push to restore")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--apply", action="store_true", help="execute (default: dry-run)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("lock-apks").set_defaults(func=cmd_lock_apks)
    pu = sub.add_parser("push")
    pu.add_argument("apk"); pu.add_argument("version_code", type=int); pu.add_argument("version_name")
    pu.add_argument("devices", nargs="+")
    pu.add_argument("--sas-hours", type=int, default=DEFAULT_SAS_HOURS)
    pu.add_argument("--blob-name", default="")
    pu.add_argument("--no-iot", action="store_true",
                    help="skip the legacy IoT twin desired.ota (signed-config OTA only)")
    pu.set_defaults(func=cmd_push)
    rv = sub.add_parser("revoke-ota", help="delete ONE device's per-device OTA blob(s)")
    rv.add_argument("device"); rv.set_defaults(func=cmd_revoke_ota)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
