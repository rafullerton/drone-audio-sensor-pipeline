# Sensor security runbook — credential revoke/rotate, OTA hygiene, quarantine

Operational tooling for the red-team follow-ups. **Designed platform-agnostic so
it ports to a Samsung Knox–managed fleet** — see *Knox portability* below.

## The portability principle

The **data-plane token allowlist is the universal kill switch** and lives in the
cloud, independent of how each device is managed:

```
INGEST_AUTH_TOKENS = { token : owner }    # Container App secret on drone-audio-ingest
```

A device whose token is removed here **cannot POST audio** — whether it's managed
by today's custom IoT-Hub provisioning or by Knox Manage tomorrow. So revoke /
rotate / quarantine **always** act here first; this layer never changes.

The **management plane** (give a device an identity, push fresh config, wipe it)
is platform-specific and sits behind `DeviceManager` in
[`scripts/sensor_cred.py`](../scripts/sensor_cred.py):
- `IotHubDeviceManager` — current fleet (Azure IoT Hub).
- `KnoxDeviceManager` — **port target**, stubbed. Implement the Knox Manage REST
  calls there; nothing else changes (`--platform knox`).

All three tools default to **dry-run / alert-only** and need `--apply` /
`--enforce` to act. They authenticate with `az` (be logged into the MCHMR Gov
subscription). Override targets via `SENSOR_*` env vars (see each script header).

---

## 1. Revoke / rotate a device credential — `scripts/sensor_cred.py`

```bash
scripts/sensor_cred.py list                                  # show the allowlist (tokens redacted)
scripts/sensor_cred.py revoke PHONE-PATRICK-004 --apply       # stolen/compromised phone
scripts/sensor_cred.py revoke PHONE-PATRICK-004 --wipe --apply # + IoT C2D remote wipe
scripts/sensor_cred.py revoke 'ARGOS-SHAW-*' --apply          # the Shaw GATEWAY token (highest value)
scripts/sensor_cred.py rotate PHONE-PATRICK-003 --apply        # new token, retire old, push to device
```

- **revoke**: drops the device's token(s) from the allowlist (+ rolls `ingest`
  so it re-reads the secret) and, on `--platform iot`, disables the IoT identity
  (+ optional `--wipe`). Effect: that device's POSTs 401 immediately; other
  sensors unaffected (per-device scoping).
- **rotate**: mints a new token for the same owner, retires the old, and pushes
  the new token to the device's config channel (IoT twin `desired.config`).
  Prints the new token (provision it if the channel doesn't auto-deliver).
- **Priority:** the `ARGOS-SHAW-*` gateway token is the highest-value credential
  (valid for any `SH0xx` station) — rotate it first/most often. It lives in the
  Shaw bridge container, not on a phone.

> NOTE: per-device revocation is *immediate and contained*; **rotation cadence /
> TTL is still manual** — schedule a periodic `rotate` (or wire short-lived
> tokens) per your policy.

---

## 2. OTA push with SAS hygiene — `scripts/ota_push.py`

The **current** OTA path (IoT-Hub twin descriptor + blob SAS). Bakes in the two
rollout lessons: a **short SAS TTL** (default 7 days, not 90) and a **hand-built
URL** (`…/apks/app-X.apk?<token>`, never `az --full-uri` which `%2F`-encodes the
path → HTTP 400).

```bash
scripts/ota_push.py lock-apks --apply                                 # make the apks container private
scripts/ota_push.py push app-release.apk 18 "Gen 3.18" PHONE-PATRICK-003 PHONE-PATRICK-004 --apply
scripts/ota_push.py push app.apk 18 "Gen 3.18" PHONE-PATRICK-003 --sas-hours 24 --apply
```

`lock-apks` removes anonymous access from the `apks` container (the SAS is the
only way in). `push` uploads, mints a short SAS, computes sha256, and sets
`desired.ota` on each device. Re-push to re-mint after expiry.

---

## 3. Anomaly quarantine watchdog — `scripts/quarantine_watch.py`

Reads cloud telemetry only (Cosmos `detections` + Redis `audio_bursts`) and flags
a device on any of: **FP spike** (too many confirmed detections), **impossible
cadence** (burst flood / backwards / future `captured_ms`), **GPS jump** (moved
faster than a fixed sensor could). Enforcement routes through
`sensor_cred.do_revoke` — i.e. the same Knox-portable kill switch.

```bash
scripts/quarantine_watch.py                       # alert-only, one pass (safe)
scripts/quarantine_watch.py --window 60 --fp-max 12 --max-kmh 200
scripts/quarantine_watch.py --enforce              # auto-revoke flagged devices
scripts/quarantine_watch.py --enforce --interval 300   # loop every 5 min
```

**Built, not deployed** (like `tier_sync`). It defaults to **alert-only** — tune
the thresholds against real fleet baselines before enabling `--enforce`, then
deploy as a small Container App / cron tick (managed identity for Cosmos+Redis;
the revoke secret-write needs a Container Apps secret-set role). Auto-revoking a
real sensor on a false positive is the risk — start alert-only.

---

## Knox portability — what changes when the fleet moves to Knox

| Concern | Today (IoT Hub) | Under Knox | Code touch point |
|---|---|---|---|
| **Data-plane kill** | remove ingest token | **unchanged** (same allowlist) | none — portable |
| Disable / wipe device | IoT identity status + C2D | Knox Manage lock / remote-wipe | `KnoxDeviceManager` |
| Re-provision a rotated token | IoT twin `desired.config` | Knox managed-app config / profile | `KnoxDeviceManager.reprovision` |
| APK distribution (OTA) | blob SAS + twin `desired.ota` | **Knox E-FOTA / Knox Manage app deploy** | replaces `ota_push.py push` |
| Anomaly detection | cloud telemetry | **unchanged** (platform-agnostic) | none — portable |

**Port checklist:** implement `KnoxDeviceManager` (disable/reprovision/wipe via the
Knox Manage REST API), swap the OTA distribution to Knox E-FOTA, and run the tools
with `--platform knox`. The token allowlist + quarantine logic are reused as-is.
