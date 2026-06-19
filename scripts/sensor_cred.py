#!/usr/bin/env python3
"""Per-device sensor credential enforcement — list / revoke / rotate.

KNOX-PORTABLE DESIGN
====================
The DATA-PLANE allowlist is the universal kill switch and lives entirely in the
cloud, independent of how each device is managed:

    INGEST_AUTH_TOKENS = { token : owner }      # a Container App secret on `ingest`

A device whose token is removed here can no longer POST audio — whether it is
managed by the current custom IoT-Hub provisioning OR by Samsung Knox / Knox
Manage later. So **revoke/rotate of the ingest token is fully portable** and is
always done here, in this script, regardless of platform.

The MANAGEMENT plane (give a device a new identity, wipe it, push fresh config)
is platform-specific and sits behind `DeviceManager`:
  - `IotHubDeviceManager` — Azure IoT Hub: disable the device identity,
    regenerate its SAS key, push the new token via twin desired, C2D wipe.
  - `KnoxDeviceManager`   — PORT TARGET: Knox Manage / Knox E-FOTA. Stubbed; fill
    in the Knox REST calls (or `knox` CLI) when the fleet moves to Knox. The
    interface is identical, so revoke/rotate don't change — only this class does.

Pick with `--platform iot|knox` (default `iot`). Every op ALSO does the portable
token kill, so even with `--platform knox` not yet implemented, the data-plane
block still takes effect.

SAFE BY DEFAULT: prints the plan and changes nothing unless `--apply` is given.

    scripts/sensor_cred.py list
    scripts/sensor_cred.py revoke PHONE-PATRICK-004 --apply        # stolen phone
    scripts/sensor_cred.py revoke 'ARGOS-SHAW-*' --apply           # gateway token
    scripts/sensor_cred.py rotate PHONE-PATRICK-003 --apply
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys

RG = os.environ.get("SENSOR_RG", "BattleLabAFTAC")
INGEST_APP = os.environ.get("SENSOR_INGEST_APP", "drone-audio-ingest")
TOKEN_SECRET = os.environ.get("SENSOR_TOKEN_SECRET", "ingest-auth-tokens")
IOT_HUB = os.environ.get("SENSOR_IOT_HUB", "drone-audio-hub-mchmr")


def az(*args: str, check: bool = True) -> str:
    r = subprocess.run(["az", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"az {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout.strip()


# ---------------------------------------------------------------- data plane --
def load_tokens() -> dict:
    raw = az("containerapp", "secret", "show", "-g", RG, "-n", INGEST_APP,
             "--secret-name", TOKEN_SECRET, "--query", "value", "-o", "tsv")
    return json.loads(raw) if raw else {}


def save_tokens(tokens: dict, apply: bool) -> None:
    """Write the token map back and force the running app to re-read it.

    Container Apps inject secrets at container start, so a secret change needs a
    new/restarted revision to take effect — we set the secret then bounce."""
    payload = json.dumps(tokens, separators=(",", ":"))
    if not apply:
        print(f"  [dry-run] would set secret {TOKEN_SECRET} ({len(tokens)} entries) + restart {INGEST_APP}")
        return
    az("containerapp", "secret", "set", "-g", RG, "-n", INGEST_APP,
       "--secrets", f"{TOKEN_SECRET}={payload}")
    # Force a new revision so the running ingest re-reads the secret.
    az("containerapp", "update", "-g", RG, "-n", INGEST_APP,
       "--set-env-vars", f"SENSOR_CRED_REV={secrets.token_hex(4)}")
    print(f"  applied: secret updated + {INGEST_APP} rolled to re-read it")


def owner_covers(owner: str, device_id: str) -> bool:
    """Token owner matching, mirroring ingest `_owner_allows`: exact id, or a
    trailing-* prefix (gateway), or bare '*' (any)."""
    if owner.endswith("*"):
        return device_id.startswith(owner[:-1])
    return owner == device_id


def device_token_keys(tokens: dict, device_id: str) -> list[str]:
    """Token values (keys of the map) whose owner exactly equals device_id, OR —
    when device_id is itself an owner pattern like 'ARGOS-SHAW-*' — equals it."""
    out = []
    for tok, owner in tokens.items():
        if owner == device_id or (not device_id.endswith("*") and owner == device_id):
            out.append(tok)
    return out


def gen_token() -> str:
    return secrets.token_urlsafe(32)


# --------------------------------------------------------- management plane --
class DeviceManager:
    """Platform-specific device-side enforcement. Cloud token kill is done by the
    caller regardless; this is the 'manage the device itself' half."""
    name = "none"

    def disable(self, device_id: str, apply: bool) -> None: ...
    def reprovision(self, device_id: str, token: str, apply: bool) -> None: ...
    def wipe(self, device_id: str, apply: bool) -> None: ...


class IotHubDeviceManager(DeviceManager):
    name = "iot"

    def disable(self, device_id, apply):
        if device_id.endswith("*"):
            print("  [iot] gateway/* owner — no single IoT identity to disable; token kill is the block")
            return
        if not apply:
            print(f"  [dry-run][iot] would disable IoT identity {device_id}"); return
        az("iot", "hub", "device-identity", "update", "-n", IOT_HUB, "-d", device_id,
           "--set", "status=disabled")
        print(f"  [iot] disabled IoT identity {device_id}")

    def reprovision(self, device_id, token, apply):
        # Push the new ingest token to the device via twin desired. (The device
        # consumes desired.config.ingest_token; if a build doesn't yet, it picks
        # the token up on its next provisioning.)
        if not apply:
            print(f"  [dry-run][iot] would push rotated token to twin desired.config of {device_id}"); return
        az("iot", "hub", "device-twin", "update", "-n", IOT_HUB, "-d", device_id,
           "--desired", json.dumps({"config": {"ingest_token": token}}))
        print(f"  [iot] pushed rotated token to {device_id} twin desired.config")

    def wipe(self, device_id, apply):
        if not apply:
            print(f"  [dry-run][iot] would send C2D wipe to {device_id}"); return
        az("iot", "hub", "invoke-device-method", "-n", IOT_HUB, "-d", device_id,
           "--method-name", "wipe", "--method-payload", "{}", check=False) or \
            az("iot", "device", "c2d-message", "send", "-n", IOT_HUB, "-d", device_id,
               "--data", "wipe", check=False)
        print(f"  [iot] wipe command sent to {device_id}")


class KnoxDeviceManager(DeviceManager):
    """PORT TARGET — Samsung Knox Manage / Knox E-FOTA.

    Implement against the Knox Manage REST API (or the `knox` CLI) when the fleet
    moves to Knox. The cloud token kill (done by the caller) already blocks the
    data plane; these methods handle the device-management side:
      - disable    -> Knox Manage: lock / unenroll the device.
      - reprovision-> Knox Manage: push the new ingest token via a managed app
                      config / Knox profile (replaces the IoT-Hub twin push).
      - wipe       -> Knox Manage: remote wipe / factory reset.
    Until implemented these no-op with a clear notice so revoke/rotate still do
    the portable token kill.
    """
    name = "knox"

    def _todo(self, op, device_id):
        print(f"  [knox] TODO: {op} {device_id} via Knox Manage API "
              f"(token kill already applied cloud-side; wire Knox here on port)")

    def disable(self, device_id, apply): self._todo("disable", device_id)
    def reprovision(self, device_id, token, apply): self._todo("reprovision", device_id)
    def wipe(self, device_id, apply): self._todo("wipe", device_id)


def manager(platform: str) -> DeviceManager:
    return {"iot": IotHubDeviceManager, "knox": KnoxDeviceManager}[platform]()


# ----------------------------------------------------------------- ops -------
def cmd_list(_args):
    tokens = load_tokens()
    print(f"ingest token allowlist ({len(tokens)} entries) — token VALUES redacted:")
    from collections import Counter
    for owner, n in sorted(Counter(tokens.values()).items()):
        kind = "GATEWAY" if owner.endswith("*") else "per-device"
        print(f"  owner={owner!r:28} [{kind}]  tokens={n}")


def do_revoke(device_id: str, platform: str = "iot", apply: bool = False,
              wipe: bool = False, compromised: bool = False) -> int:
    """Revoke a device: the portable data-plane token kill (always) + the
    pluggable management-plane disable. Reusable by the quarantine watchdog.
    Returns the number of tokens removed.

    ANCHOR GUARDRAIL (remote unattended fleet): the IoT Hub identity (or DPS
    enrollment) is the device's DURABLE RECOVERY ANCHOR. A sensor dark for
    months — solar panel snowed over — recovers on wake by re-authenticating to
    IoT Hub and pulling fresh config (incl. a re-rotated token) from its twin.
    Disabling that identity destroys the only remote-recovery path, leaving a
    truck roll as the sole fix. So the data-plane token kill (revocable AND
    re-issuable cloud-side, so recoverable) is the default block; the IoT
    identity is touched ONLY when the device is genuinely `compromised=True`.
    `wipe` likewise implies compromise (you don't remote-wipe a device you intend
    to recover). Merely-offline / suspected-abused → token kill only."""
    tokens = load_tokens()
    keys = device_token_keys(tokens, device_id)
    print(f"revoke {device_id}: {len(keys)} token(s) in the allowlist"
          + ("  [COMPROMISED — anchor will be disabled]" if (compromised or wipe) else ""))
    if not keys:
        print("  (no matching token — already revoked or unknown device)")
    for k in keys:                       # 1) DATA PLANE (portable, recoverable kill switch)
        tokens.pop(k, None)
    save_tokens(tokens, apply)
    mgr = manager(platform)              # 2) MANAGEMENT PLANE (pluggable)
    if compromised or wipe:
        mgr.disable(device_id, apply)    # destroys the recovery anchor — only on compromise
        if wipe:
            mgr.wipe(device_id, apply)
    else:
        print("  [anchor preserved] IoT identity left enabled so the device can "
              "self-recover from its twin on reconnect (pass --compromised to disable it)")
    return len(keys)


def cmd_revoke(args):
    do_revoke(args.device, args.platform, args.apply, args.wipe, args.compromised)
    print("done" if args.apply else "dry-run only — re-run with --apply to enforce")


def cmd_rotate(args):
    if args.device.endswith("*"):
        print("rotate of a gateway/* owner: generating ONE new gateway token")
    tokens = load_tokens()
    old = device_token_keys(tokens, args.device)
    tok = gen_token()
    tokens[tok] = args.device                      # new token, same owner scope
    for k in old:                                  # retire the old token(s)
        tokens.pop(k, None)
    print(f"rotate {args.device}: +1 new token, -{len(old)} old")
    save_tokens(tokens, args.apply)
    manager(args.platform).reprovision(args.device, tok, args.apply)
    if args.apply:
        print(f"  NEW TOKEN (provision to the device's config channel): {tok}")
    else:
        print("  dry-run only — re-run with --apply to rotate (token printed then)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--platform", choices=["iot", "knox"], default="iot",
                   help="device-management plane (default iot; knox = port target)")
    p.add_argument("--apply", action="store_true", help="execute (default: dry-run)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list").set_defaults(func=cmd_list)
    r = sub.add_parser("revoke"); r.add_argument("device")
    r.add_argument("--wipe", action="store_true", help="C2D remote-wipe (implies --compromised)")
    r.add_argument("--compromised", action="store_true",
                   help="device is compromised: ALSO disable the IoT identity (destroys the "
                        "remote-recovery anchor). Omit for offline/abused devices you intend to recover.")
    r.set_defaults(func=cmd_revoke)
    ro = sub.add_parser("rotate"); ro.add_argument("device"); ro.set_defaults(func=cmd_rotate)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
