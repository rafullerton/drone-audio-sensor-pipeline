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
by today's device-signing flow or by Knox Manage tomorrow. So revoke /
rotate / quarantine **always** act here first; this layer never changes.

> **IoT Hub decommissioned (2026-06-20).** There is no IoT Hub, DPS, device twin,
> or C2D. The app-runtime management plane is now **device-signed HTTPS**
> ("Barrel Proof"): phones enroll/rotate an ES256 key (`/v1/enrollment/*`), sign
> every burst (`X-Device-JWS`), and pull config + commands from signed
> `/v1/device-config`. For phones the **signature** is the auth; the per-device
> bearer token (`sensor_cred`) remains the transport auth for token feeders
> (Shaw `ARGOS-SH*`, webcam, `GOV-*`).

The **management plane** (give a device an identity, push fresh config, wipe it)
is platform-specific and sits behind `DeviceManager` in
[`scripts/sensor_cred.py`](../scripts/sensor_cred.py):
- `IotHubDeviceManager` — **retired** with the IoT Hub (2026-06-20). The live
  app-runtime management plane is now the **device-signing flow**: revoke a key in
  the `device_keys` registry (status=revoked) and/or push a signed `wipe` via
  `/v1/device-config`; re-enroll with a fresh OTP. (`sensor_cred.py`'s class still
  carries the legacy name pending a rename.)
- `KnoxDeviceManager` — **port target**, stubbed. Implement the Knox Manage REST
  calls there; nothing else changes (`--platform knox`).

All three tools default to **dry-run / alert-only** and need `--apply` /
`--enforce` to act. They authenticate with `az` (be logged into the MCHMR Gov
subscription). Override targets via `SENSOR_*` env vars (see each script header).

---

## 1. Revoke / rotate a device credential — `scripts/sensor_cred.py`

```bash
scripts/sensor_cred.py list                                  # show the allowlist (tokens redacted)
scripts/sensor_cred.py revoke GRANITE-004 --apply             # stolen/compromised phone
scripts/sensor_cred.py revoke GRANITE-004 --wipe --apply      # + signed /v1/device-config remote wipe
scripts/sensor_cred.py revoke 'GOV-*' --apply                 # a gateway/feeder token
scripts/sensor_cred.py rotate GRANITE-003 --apply             # new token, retire old, push to device
```

> Phones no longer bear ingest tokens at all — their **signature is the auth**
> (per-origin enforce), so for a phone the meaningful kill is the **signing-key
> revoke** (`--compromised`/`--wipe`, or flip `device_keys` status). The token
> allowlist still gates every token feeder (gov, webcam, any gateway).

- **revoke**: drops the device's token(s) from the allowlist (+ rolls `ingest`
  so it re-reads the secret). By default this is a **data-plane-only**,
  *recoverable* block — the device's POSTs 401 immediately, but its **signing key
  (the recovery anchor) is left active** in `device_keys` so it can self-recover on
  reconnect. Pass **`--compromised`** (or `--wipe`, which implies it) to ALSO
  revoke the signing key — do that only for a genuinely lost/hostile device,
  never for one you intend to recover (see *Remote recovery* below).
- **rotate**: mints a new token for the same owner, retires the old, and stages
  the new token on the device's signed config channel
  (`/v1/device-config`, **snake_case** `ingest_token` — matches what the phone
  reads). Prints the new token. Safe for the unattended fleet: a device offline
  during the rotation picks up the new token from its next `/v1/device-config`
  poll the moment it reconnects.
- **Priority:** gateway-scope (`PREFIX-*`) tokens are the highest-value
  credentials — one token covers a whole fleet — so rotate those first/most
  often. They live in the gateway/feeder container, never on a phone.

> NOTE: per-device revocation is *immediate and contained*. Rotation is now
> recovery-safe (the device re-pulls from `/v1/device-config`), so a periodic
> `rotate` cadence is fine — keep the config-reconciler running so a
> freshly-rotated token is staged for a sleeping device's next config poll.
> (`scripts/twin_refresh.py` still carries the legacy twin-based name pending its
> port to the `/v1/device-config` path — see *Remote recovery* below.)

---

## Remote recovery — unattended-for-months fleet

Sensors live in remote sites, unattended for months, and must self-recover from
an unexpected outage (solar panel snowed over → wind clears it → cold boot, **no
human on site**). The recovery loop:

```
device wakes → signs a request with its DURABLE ES256 key (kid still active)
             → GETs /v1/device-config
             → applies config.ingest_token / ingest_url  (snake_case)
             → resumes POSTing audio
```

Two halves keep this working:

- **Device half** — `AudioCaptureService` (Gen 3.18+) fetches signed config on
  every cold boot / reconnect and reads the **snake_case**
  `ingest_token`/`ingest_url` the cloud serves (camelCase kept as a fallback).
  *Before Gen 3.18 it read only camelCase, so a rotated token was silently
  dropped — that defeated recovery.* It reports `ingestTokenRev` (last 6 chars,
  never the secret) on its signed SoH (`/v1/soh`) so the cloud can confirm uptake.
- **Cloud half** — [`scripts/twin_refresh.py`](../scripts/twin_refresh.py)
  (legacy name; reconciles the `/v1/device-config` payload now that the twin is
  gone) keeps each device's recovery payload valid *right now*: reconciles the
  served `ingest_token` against the live allowlist (so a device that was dark
  during a rotation wakes to the CURRENT token, not a stale one) and re-mints the
  short-lived OTA SAS for the already-uploaded blob before it lapses. Run it on a
  schedule:

  ```bash
  scripts/twin_refresh.py                       # dry-run: show token/SAS drift
  scripts/twin_refresh.py --apply               # reconcile token + re-mint OTA SAS
  scripts/twin_refresh.py --apply --interval 21600   # loop every 6 h (Container App tick)
  ```

**The anchor rule.** The device's active **signing key (kid)** is the *only*
remote-recovery anchor — revoking it strands the device until a truck roll
(re-enroll). So:
- `sensor_cred.py revoke` preserves the anchor by default; `--compromised`/`--wipe`
  are the only ways to disable it, and they're hand-only.
- `quarantine_watch.py --enforce` **suspends** (recoverable token kill) and
  **never** disables the anchor — a false positive is a fixable suspension.
- The quarantine flood rule judges the **captured-time span** of bursts, not the
  raw arrival count, so a device flushing its backlog on reconnect is not
  mistaken for an injection flood.

> When a device is genuinely down for *weeks*, a human is expected. The
> recovery loop covers the *unexpected* multi-month outage that clears on its
> own — the device must come back by itself, and nothing in the tooling may
> have burned its anchor in the meantime.

---

## 2. OTA push with SAS hygiene — `scripts/ota_push.py`

The OTA path (a signed `/v1/device-config` `ota` descriptor + blob SAS; this
replaced the retired IoT-Hub twin descriptor). Bakes in the two
rollout lessons: a **short SAS TTL** (default 7 days, not 90) and a **hand-built
URL** (`…/apks/app-X.apk?<token>`, never `az --full-uri` which `%2F`-encodes the
path → HTTP 400).

```bash
scripts/ota_push.py --apply lock-apks                                  # make the apks container private
scripts/ota_push.py --apply push app-release.apk 30 "Gen 3.30" GRANITE-003 GRANITE-004
scripts/ota_push.py --apply push app.apk 30 "Gen 3.30" GRANITE-003 --sas-hours 24
scripts/ota_push.py --apply revoke-ota GRANITE-004                     # kill ONE phone's OTA access
```

`lock-apks` removes anonymous access from the `apks` container (the SAS is the
only way in). `push` uploads, mints a short SAS, computes sha256, and sets the
`ota` descriptor served to each device via signed `/v1/device-config`. Re-push to
re-mint after expiry. (`--apply` is a GLOBAL flag — it goes BEFORE the subcommand.)

**Per-device SAS.** `push` gives each phone its **own blob path**
(`apks/<device>/app-X.apk`) and its **own SAS** — no shared OTA credential, so a
leaked/stale URL is one phone's, not the fleet's, and `revoke-ota <device>` kills
just that phone's OTA (deletes its blobs; others untouched). A plain service SAS
is deterministic (same blob+perms+expiry+key ⇒ identical token), so the distinct
*blobs* are what make the tokens genuinely per-phone; this also avoids the
stored-access-policy 5-per-container limit, so it scales to a large fleet.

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

**Deployed ALERT-ONLY since 2026-06-19** as Container App
`drone-audio-quarantine-watch` (scans every 300 s; logs anomalies, takes no
action). Tune the thresholds against real fleet baselines before flipping
`QUARANTINE_ENFORCE=1` — auto-revoking a shared gateway token on a false
positive would drop every station behind it, so enforce stays off. Its TF var
`quarantine_watch_enabled` defaults **false** — pass it true on any full apply
or the running app gets destroyed.

---

## Knox portability — what changes when the fleet moves to Knox

| Concern | Today (device-signing) | Under Knox | Code touch point |
|---|---|---|---|
| **Data-plane kill** | remove ingest token | **unchanged** (same allowlist) | none — portable |
| Disable / wipe device | revoke `device_keys` kid + signed `wipe` via `/v1/device-config` | Knox Manage lock / remote-wipe | `KnoxDeviceManager` |
| Re-provision a rotated token | signed `/v1/device-config` | Knox managed-app config / profile | `KnoxDeviceManager.reprovision` |
| **Keep recovery payload fresh** | `twin_refresh.py` (reconciles `/v1/device-config`) | Knox managed-app config sync | port the reconciler to Knox config push |
| APK distribution (OTA) | blob SAS + signed `/v1/device-config` `ota` | **Knox E-FOTA / Knox Manage app deploy** | replaces `ota_push.py push` |
| Anomaly detection | cloud telemetry | **unchanged** (platform-agnostic) | none — portable |

**Port checklist:** implement `KnoxDeviceManager` (disable/reprovision/wipe via the
Knox Manage REST API), swap the OTA distribution to Knox E-FOTA, and run the tools
with `--platform knox`. The token allowlist + quarantine logic are reused as-is.
