#!/usr/bin/env python3
"""Set the OTA fleet target for a site — the "upload a new version" step.

The ota_converge scheduled job distributes whatever this points at. Run this once
per release; the job (cron */10) then rolls it to every connected phone and any
that reconnect later.

  scripts/ota_set_target.py <apk> <version_code> "Gen 3.X" [--site Patrick] --apply

It (1) uploads the APK to the SHARED master blob apks/_<site-lower>/app-<vc>.apk,
(2) writes device_config["_ota_target:<site>"] = {version_code, version_name,
sha256, blob}. No per-device work — the job handles per-device descriptors + SAS.

Safe by default (prints the plan); --apply to execute. Cosmos via AzureCliCredential.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys

RG = os.environ.get("SENSOR_RG", "BattleLabAFTAC")
STORAGE = os.environ.get("SENSOR_STORAGE", "droneaudioarchmchmr")
APKS_CONTAINER = os.environ.get("SENSOR_APKS_CONTAINER", "apks")
COSMOS_EP = "https://drone-audio-detections-mchmr-tx.documents.azure.us:443/"


def az(*a: str) -> str:
    r = subprocess.run(["az", *a], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"az {' '.join(a)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("apk"); p.add_argument("version_code", type=int); p.add_argument("version_name")
    p.add_argument("--site", default="Patrick")
    p.add_argument("--apply", action="store_true")
    args = p.parse_args()
    if not os.path.isfile(args.apk):
        sys.exit(f"APK not found: {args.apk}")
    sha = hashlib.sha256(open(args.apk, "rb").read()).hexdigest()
    blob = f"_{args.site.lower()}/app-{args.version_code}.apk"
    print(f"target {args.site}: vc={args.version_code} '{args.version_name}' sha256={sha[:16]}… blob={blob}")
    if not args.apply:
        print(f"  [dry-run] would upload {args.apk} -> {APKS_CONTAINER}/{blob} and set _ota_target:{args.site}")
        return
    key = az("storage", "account", "keys", "list", "-g", RG, "-n", STORAGE, "--query", "[0].value", "-o", "tsv")
    az("storage", "blob", "upload", "-c", APKS_CONTAINER, "-n", blob, "-f", args.apk,
       "--overwrite", "--account-name", STORAGE, "--account-key", key, "--no-progress")
    print(f"  uploaded master blob {APKS_CONTAINER}/{blob}")
    from azure.cosmos import CosmosClient
    from azure.identity import AzureCliCredential
    cont = (CosmosClient(COSMOS_EP, credential=AzureCliCredential())
            .get_database_client("drone").get_container_client("device_config"))
    tid = f"_ota_target:{args.site}"
    doc = {"id": tid, "device_id": tid, "type": "ota_target", "site": args.site,
           "version_code": args.version_code, "version_name": args.version_name,
           "sha256": sha, "blob": blob}
    cont.upsert_item(doc)
    print(f"  set {tid} — ota_converge will roll vc={args.version_code} to the {args.site} fleet on its next run")


if __name__ == "__main__":
    main()
