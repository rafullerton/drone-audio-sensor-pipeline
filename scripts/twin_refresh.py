#!/usr/bin/env python3
"""Cloud-side twin refresher — keep each sensor's recovery payload fresh.

THE UNATTENDED-FLEET RECOVERY CONTRACT
======================================
Sensors live in remote locations, unattended for months, and must self-recover
from an unexpected outage (solar panel snowed over → wind clears it → the device
cold-boots with NO human on site). The recovery path is:

    device wakes → re-authenticates to IoT Hub with its DURABLE identity key
                 → fetches `desired` from its twin
                 → applies desired.config.ingest_token / ingest_url
                 → resumes POSTing audio.

For that to work the twin must always hold creds that are VALID RIGHT NOW:
  - the **ingest token** the device reads must be the one currently in the
    `ingest` allowlist (if it was rotated while the device was dark, the twin
    must carry the NEW token — otherwise the device wakes to a 401 it can't fix
    itself). The token never expires, but it CAN drift out of sync after a
    rotation, so we reconcile it here.
  - the **OTA SAS** in `desired.ota.url` is short-lived (7 d) by hygiene policy.
    A device offline for months wakes to an expired OTA URL. OTA isn't needed to
    recover the data plane (the token is), but to keep OTA usable we re-mint the
    SAS for the SAME already-uploaded blob (no re-upload) before it lapses.

This script reconciles both, for every registered device, on a schedule. It is
the cloud half of the recovery loop; AudioCaptureService.handleDesired is the
device half. Run it hourly/daily as a Container App tick (managed identity) or by
hand. SAFE BY DEFAULT: prints the plan; --apply to write twins.

ANCHOR SAFETY: this script NEVER disables/rotates an IoT identity. It only
refreshes the twin payload a recovering device reads. Disabling the anchor is a
hand-only, --compromised operation in sensor_cred.py — see that script.

    scripts/twin_refresh.py                       # dry-run: show drift for all devices
    scripts/twin_refresh.py --apply               # reconcile token + re-mint OTA SAS
    scripts/twin_refresh.py --device PHONE-PATRICK-003 --apply
    scripts/twin_refresh.py --ota-renew-within-hours 48 --apply   # re-mint SAS expiring soon
    scripts/twin_refresh.py --apply --interval 21600              # loop every 6 h
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.parse

RG = os.environ.get("SENSOR_RG", "BattleLabAFTAC")
IOT_HUB = os.environ.get("SENSOR_IOT_HUB", "drone-audio-hub-mchmr")
INGEST_APP = os.environ.get("SENSOR_INGEST_APP", "drone-audio-ingest")
TOKEN_SECRET = os.environ.get("SENSOR_TOKEN_SECRET", "ingest-auth-tokens")
STORAGE = os.environ.get("SENSOR_STORAGE", "droneaudioarchmchmr")
APKS_CONTAINER = os.environ.get("SENSOR_APKS_CONTAINER", "apks")
BLOB_SUFFIX = os.environ.get("SENSOR_BLOB_SUFFIX", "core.usgovcloudapi.net")
# Default ingest URL written to twins that lack one (recovery seed).
INGEST_URL = os.environ.get("SENSOR_INGEST_URL", "")
OTA_SAS_HOURS = int(os.environ.get("SENSOR_OTA_SAS_HOURS", "168"))  # 7 days, matches ota_push


def az(*args, check=True):
    r = subprocess.run(["az", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"az {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


# ------------------------------------------------------------ token allowlist --
def load_tokens() -> dict:
    raw = az("containerapp", "secret", "show", "-g", RG, "-n", INGEST_APP,
             "--secret-name", TOKEN_SECRET, "--query", "value", "-o", "tsv")
    return json.loads(raw) if raw else {}


def owner_covers(owner: str, device_id: str) -> bool:
    """Mirror ingest `_owner_allows`: exact id, trailing-* prefix, or bare '*'."""
    if owner.endswith("*"):
        return device_id.startswith(owner[:-1])
    return owner == device_id


def live_token_for(tokens: dict, device_id: str) -> str | None:
    """The token whose owner currently covers this device. Prefer an exact-owner
    match over a gateway/* match (a phone with its own token, not the gateway)."""
    exact = [t for t, o in tokens.items() if o == device_id]
    if exact:
        return exact[0]
    covering = [t for t, o in tokens.items() if owner_covers(o, device_id)]
    return covering[0] if covering else None


# ------------------------------------------------------------------- devices --
def list_devices() -> list[str]:
    raw = az("iot", "hub", "device-identity", "list", "-n", IOT_HUB,
             "--query", "[].deviceId", "-o", "json")
    return json.loads(raw) if raw else []


def get_twin(device_id: str) -> dict:
    raw = az("iot", "hub", "device-twin", "show", "-n", IOT_HUB, "-d", device_id, "-o", "json")
    return json.loads(raw) if raw else {}


def set_desired(device_id: str, desired: dict, apply: bool) -> None:
    if not apply:
        print(f"    [dry-run] would patch twin desired of {device_id}: {list(desired)}")
        return
    az("iot", "hub", "device-twin", "update", "-n", IOT_HUB, "-d", device_id,
       "--desired", json.dumps(desired))
    print(f"    patched twin desired of {device_id}: {list(desired)}")


# --------------------------------------------------------------- OTA SAS remint --
def storage_key() -> str:
    return az("storage", "account", "keys", "list", "-g", RG, "-n", STORAGE,
              "--query", "[0].value", "-o", "tsv")


def sas_expiry_from_url(url: str):
    """Parse the `se` (signed-expiry) param from a blob SAS URL -> datetime|None."""
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        se = q.get("se", [None])[0]
        if not se:
            return None
        se = se.replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(se)
    except Exception:
        return None


def blob_name_from_url(url: str) -> str | None:
    """`…/apks/app-3.18.apk?<sas>` -> `app-3.18.apk` (the hand-built-URL shape)."""
    try:
        path = urllib.parse.urlparse(url).path
        marker = f"/{APKS_CONTAINER}/"
        if marker in path:
            return path.split(marker, 1)[1]
    except Exception:
        pass
    return None


def remint_ota_sas(ota: dict, key: str, apply: bool) -> dict | None:
    """Re-mint the SAS for the blob already referenced by desired.ota, keeping
    versionCode/versionName/sha256 — no re-upload. Returns a new ota dict or None
    if it can't (no url / blob name unparseable)."""
    url = ota.get("url", "")
    blob = blob_name_from_url(url)
    if not blob:
        print("    OTA: can't parse blob name from existing url — skip (re-push via ota_push.py)")
        return None
    expiry = (datetime.datetime.now(datetime.timezone.utc)
              + datetime.timedelta(hours=OTA_SAS_HOURS)).strftime("%Y-%m-%dT%H:%MZ")
    if not apply:
        print(f"    [dry-run] would re-mint {OTA_SAS_HOURS}h SAS for {blob} (expires {expiry})")
        new = dict(ota); new["url"] = f"<refreshed-sas expires {expiry}>"
        return new
    token = az("storage", "blob", "generate-sas", "-c", APKS_CONTAINER, "-n", blob,
               "--permissions", "r", "--expiry", expiry, "--https-only",
               "--account-name", STORAGE, "--account-key", key, "-o", "tsv")
    # Hand-built URL — never --full-uri (it %2F-encodes the path -> 400).
    new = dict(ota)
    new["url"] = f"https://{STORAGE}.blob.{BLOB_SUFFIX}/{APKS_CONTAINER}/{blob}?{token}"
    print(f"    OTA: re-minted SAS for {blob} (expires {expiry})")
    return new


# ---------------------------------------------------------------------- main --
def refresh_device(device_id: str, tokens: dict, args, key_holder: dict) -> None:
    twin = get_twin(device_id)
    desired = (twin.get("properties", {}) or {}).get("desired", {}) or {}
    cfg = desired.get("config", {}) or {}
    ota = desired.get("ota", {}) or {}
    patch: dict = {}

    # 1) ingest token reconcile — the recovery-critical field.
    live = live_token_for(tokens, device_id)
    if live is None:
        print(f"  {device_id}: no allowlist token (revoked/unknown) — leaving twin as-is")
    else:
        cur = cfg.get("ingest_token") or cfg.get("ingestToken")
        if cur != live:
            patch.setdefault("config", {})["ingest_token"] = live
            print(f"  {device_id}: token DRIFT — twin …{(cur or '')[-6:]!r} vs live …{live[-6:]!r} → refresh")
        else:
            print(f"  {device_id}: token in sync (…{live[-6:]})")
        # Seed ingest_url if the twin lacks one and we were given a default.
        if INGEST_URL and not (cfg.get("ingest_url") or cfg.get("ingestUrl")):
            patch.setdefault("config", {})["ingest_url"] = INGEST_URL

    # 2) OTA SAS re-mint if expiring within the renew window.
    if ota.get("url"):
        exp = sas_expiry_from_url(ota["url"])
        if exp is None:
            print(f"  {device_id}: OTA url has no parseable expiry — skip")
        else:
            hrs_left = (exp - datetime.datetime.now(datetime.timezone.utc)).total_seconds() / 3600.0
            if hrs_left <= args.ota_renew_within_hours:
                print(f"  {device_id}: OTA SAS expires in {hrs_left:.0f}h (≤ {args.ota_renew_within_hours}h) → re-mint")
                if "key" not in key_holder:
                    key_holder["key"] = storage_key() if args.apply else ""
                new_ota = remint_ota_sas(ota, key_holder["key"], args.apply)
                if new_ota:
                    patch["ota"] = new_ota
            else:
                print(f"  {device_id}: OTA SAS healthy ({hrs_left:.0f}h left)")

    if patch:
        set_desired(device_id, patch, args.apply)


def run_once(args):
    tokens = load_tokens()
    devices = [args.device] if args.device else list_devices()
    print(f"twin refresh: {len(devices)} device(s), allowlist {len(tokens)} token(s)"
          + ("  [APPLY]" if args.apply else "  [dry-run]"))
    key_holder: dict = {}
    for dev in devices:
        try:
            refresh_device(dev, tokens, args, key_holder)
        except Exception as e:
            print(f"  {dev}: refresh error (continuing): {e}")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--device", help="single device id (default: all registered)")
    p.add_argument("--apply", action="store_true", help="write twins (default: dry-run)")
    p.add_argument("--ota-renew-within-hours", type=float, default=48.0,
                   help="re-mint the OTA SAS if it expires within this many hours")
    p.add_argument("--interval", type=int, default=0, help="loop every N seconds (0 = one pass)")
    args = p.parse_args()
    while True:
        try:
            run_once(args)
        except Exception as e:
            print(f"  scan error (continuing): {e}")
        if args.interval <= 0:
            break
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
