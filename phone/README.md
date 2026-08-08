# Drone Sensor — phone app (Azure)

Android dedicated-device sensor app (codeword **"Bonded"**), ported from the GCP
build to the Azure design. The capture pipeline, kiosk/Device-Owner hardening,
connectivity watchdog, and installer Wi-Fi flow carry over; the **cloud
integration** runs entirely over **device-signed HTTPS** ("Barrel Proof"
device-signing), and **push updates (OTA)** are delivered through the same
signed config path.

> **History — IoT Hub decommissioned (2026-06-20).** Both Azure IoT hubs were
> deleted. There is no IoT Hub, DPS, device twins, or C2D anywhere anymore. The
> management plane is now the device-signed HTTPS endpoints described below.
> `iot/IotHubManager` still exists but is gated off (`AppConfig.iotEnabled`
> defaults `false`, so it is never started).

## Two planes (mirrors the backend)

```
                 ┌── management ──▶ device-signed HTTPS (ingest service)
phone ───────────┤      • SoH: SohUploader -> signed POST /v1/soh (60s)
                 │      • config/OTA/commands: ConfigPoller -> Azure-signed POST /v1/device-config
                 │      • enrollment + key rotation: POST /v1/enrollment/{challenge,register,status,rotate}
                 │
                 └── data ───────▶ HTTPS POST 5s FLAC bursts ──▶ ingest ──▶ Redis stream
```

- **Management — device-signed HTTPS.** Identity is an ES256 key in the Android
  Keystore; the key id is `kid = base64url(SHA-256(SPKI))` (codeword
  "Proofmark"), and the registry lives in Cosmos `device_keys` + `device_slots`.
  `health/SohUploader` signs and POSTs SoH to `/v1/soh` (lands in Redis
  `sensors:soh`, payload includes `appVersion`); `ConfigPoller` polls
  Azure-signed `/v1/device-config` for capture on/off, `soh_interval`,
  `config_version`, `key_expires_at`, the OTA descriptor, and remote commands
  (wipe/reboot); `KeyRotator` learns expiry via `/v1/enrollment/status` and
  rotates before expiry (new pubkey signed by the current key ->
  `/v1/enrollment/rotate` -> Azure-signed ACK). No audio ever crosses this plane.
- **Data — HTTPS ingest.** `audio/AudioFrameProducer` captures at **48 kHz
  native** and anti-alias decimates to 16 kHz (`AntiAliasDecimator`,
  Blackman-windowed sinc, /3 — fixes 6.5–8 kHz aliasing; falls back to direct
  16 k if the native rate won't open). `stream/AudioUploader` encodes each
  5-second burst
  to FLAC and POSTs it (metadata in headers, FLAC in the body) to the ingest
  endpoint, signing the burst with an ES256 compact JWS in the `X-Device-JWS`
  header (`audio_sha256` binds the body). Ingest `XADD`s it to the Redis stream.
  This is the production analog of the simulator's direct Redis write — real
  phones never reach Redis. Phones (any site-codeword device-id prefix) **must**
  carry a valid signature (`INGEST_ENFORCE_SIGNED_PREFIXES`) — the signature is
  the auth, no bearer token; token-auth feeders are exempt.

## Destination concealment (encrypted ≠ hidden)

**All phone traffic is HTTPS/TLS** — bursts, SoH, `/v1/device-config`, and every
`/v1/enrollment/*` — plus **certificate pinning** for the direct-to-Azure path
(`net/TlsClients`), and enrollment refuses any non-`https://` URL. There is **no
plaintext `http://`** anywhere in the app, so the *payload* is opaque on the wire.

But **TLS hides *what* you send, not *who* you talk to.** Even fully encrypted, a
passive on-path observer still learns the destination through four side channels:

| Leak | What it exposes | Mitigation |
|---|---|---|
| **DNS** | hostname is resolved in **cleartext** (UDP/53) before TLS | **Private DNS (DoT)**, strict mode |
| **TLS SNI** | destination hostname sent in cleartext in the ClientHello (TLS 1.2 **and** 1.3) | **gateway relay**; ECH where available |
| **Destination IP** | target IP maps to Azure US-Gov ranges | **gateway relay** (front IP), or reach gateway by IP |
| **Traffic shape** | 5 s burst cadence + sizes ⇒ "audio sensor streaming" | padding/jitter (usually overkill) |

### Gateway relay — the real destination-hider
The app is built to front through a **middle-man gateway** (Cloud Run / AWS /
on-prem) instead of the Gov ingest: it forwards `/v1/bursts`, `/v1/enrollment/*`,
and config **opaquely**, and the gateway→ingest leg is separately TLS-validated
out of the observer's view (`net/TlsClients`, and the "relay forwards opaquely"
notes in `KeyRotator`/`ConfigPoller`/`SohUploader`). Point the kit's ingest URL
at the gateway and the visible DNS/SNI/IP/cert all become the **gateway's**
(innocuous), not the Gov backend's. Reaching the gateway **by IP** drops the DNS
lookup for the backend entirely (handle SNI/pinning deliberately if you do).

### Private DNS (DoT) — plugs the DNS leak
Android's built-in **Private DNS** encrypts DNS lookups via **DNS-over-TLS** to a
chosen resolver, so the hostname isn't leaked before TLS. Use **strict mode**
("Private DNS provider hostname") — it **fails closed** (no plaintext fallback),
unlike "Automatic" which can silently downgrade. Prefer a resolver you control.
It closes the DNS channel **only** — SNI + IP still leak, so pair it with the
gateway. Enforcement: the Device-Owner API (`setGlobalPrivateDnsModeSpecifiedHost`)
is **API 29+**; the **S8 is Android 9 (API 28)**, so enforce via **Knox MDM** or
set it manually (Settings → Connections → More connection settings → Private DNS).

**Net:** in transit everything is encrypted + pinned; nothing is plaintext. To
also **hide the destination**, front through the **gateway** and turn on
**strict Private DNS** — TLS alone won't conceal where the traffic goes.

## Push updates (OTA)

`update/OtaUpdater` is driven by the OTA descriptor carried in the Azure-signed
`/v1/device-config` response (`ConfigPoller`), which replaces the old IoT twin
desired + C2D + IoT OTA descriptor:

```json
"ota": {
  "versionCode": 2,
  "versionName": "Gen 3.2",
  "url": "https://<acct>.blob.core.usgovcloudapi.net/apks/app-3.2.apk?<SAS>",
  "sha256": "<hex>"
}
```

When `versionCode` exceeds the installed build, the app downloads the APK from
Blob storage, verifies the sha256, and installs it:
- **Device Owner (kiosk phones): silent install** via `PackageInstaller`.
- Otherwise: an operator-confirmed install (`OtaInstallReceiver` surfaces the
  prompt).

No Google Play / Android Management API / ADU dependency — fits Gov/airgapped
deployment, and reuses the Blob storage already in the stack.

## Provisioning / enrollment

Enrollment is self-service over the signed path (service codeword "Rickhouse").
On first boot `EnrollmentProvisioner` generates its Keystore key and enrolls
(`POST /v1/enrollment/challenge` -> `register`):

- **Knox batch OTP** (`RestrictionsManager` restriction `enrollment_otp`) is
  auto-accepted; the OTP carries the site.
- **Field / no-OTP** devices send `otp=""`, land as **manual approval** in the
  admin **Pending Phones** page, and adopt their assigned name once approved.

**Device IDs are codeword-based: `<CODEWORD>-<NNN>` — the site name is never
embedded.** Each site maps to one opaque codeword (e.g. `GRANITE`=Patrick,
`MESO`=Camp Lejeune), defined in `admin/src/admin/site.py` +
`ingest/src/ingest/codewords.py`. So a Camp Lejeune phone is `MESO-001`,
`MESO-002`, … — assigned server-side at acceptance, **not** baked into the build.

If the server later deprovisions a device (its key/slot deleted), the phone's
`KeyRotator` detects the `404` on `/v1/enrollment/status`, resets its identity,
and re-files as pending for re-vetting — no manual phone reset needed.

Build-time config (gradle `-P`, baked into BuildConfig via `ProvisioningPayload`)
supplies only the ingest URL — site and device name are assigned server-side:

```bash
./gradlew :app:installDebug \
    -PingestUrl=https://ingest.example.us/v1/bursts
```

### Adding a new site

Two edits, both one line (see comments at both map locations):

1. Add the site → codeword row to **both** `SITE_CODEWORDS` dicts
   (`admin/src/admin/site.py` and `ingest/src/ingest/codewords.py`).
2. Add the codeword (trailing `-`) to the ingest container's
   `INGEST_ENFORCE_SIGNED_PREFIXES` env so that site's phone bursts stay
   signature-enforced. Then rebuild/redeploy both images.

`versionName` follows the "Gen 3.X" scheme. Make the app Device Owner on
factory-fresh hardware:

```bash
adb shell dpm set-device-owner com.dronesensor.app/.admin.DeviceOwnerReceiver
```

## Build & sign release APKs

Bonded's Standard and Knox release APKs are built and signed with their existing
signer lineages held in **Azure Government Key Vault**. From the repository root:

```bash
GANON_EXPORT_PYTHON=/path/to/python-with-required-sklearn \
  phone/tools/build_apks.sh 'https://<host>/v1/bursts'
```

`GANON_EXPORT_PYTHON` must point at a Python with the GANON gate-export deps
(scikit-learn) — it is consumed by `phone/tools/stage_ganon.sh`, which the build
script runs first. The result lands in `phone/build/release-apks/`
(`dronesensor-bonded<V>-standard.apk`, `dronesensor-bonded<V>-knox.apk`, plus R8
mapping files); set `KNOX_APP_ID=com.connectivity.agent` for the optional legacy
Knox package. Bonded Standard signs with its historical certificate (the Key
Vault **debug** profile — a certificate name, **not** a debug build: the APK is a
non-debuggable, R8-minified production release); Knox signs with the **release**
certificate.

**Full runbook (Azure prerequisites, key custody, signing lineages, outputs,
recovery copies): [`../docs/ANDROID_APK_SIGNING.md`](../docs/ANDROID_APK_SIGNING.md).**

## Prebuilt kits (fastest — no toolchain)

Two ready-to-flash bundles so a field tech can provision a phone without the
Android build tools — same `provision.sh` flow, different APK:

- **`phone/kit/`** — plain debug build (readable stacks; dev/bench use).
- **`phone/kit_rel/`** — **R8-obfuscated** production build for field devices;
  see [`kit_rel/README.md`](kit_rel/README.md) for the mandatory on-device smoke
  test. Release APKs are built + signed via the Azure Key Vault flow — see
  [Build & sign release APKs](#build--sign-release-apks) below.

Each contains:

- `dronesensor-gen3.<N>[-obf]-debug.apk` — prebuilt app with the Gov-cloud
  ingest URL baked in.
- `provision.sh` — one command that runs **steps 3–5 below** (install → set
  Device Owner → keep awake + launch → watch logcat until it files `PENDING`).

```bash
cd phone/kit
./provision.sh                 # clean install on a fresh device
# then approve in admin → Pending Phones (pick a site → <CODEWORD>-NNN)
```

**Reloading a phone that already has the app.** The app installs itself as
Device Owner, and Android will **not** let adb remove a (non-`testOnly`) Device
Owner, clear its data, or uninstall it — so a plain reinstall keeps the **old
identity** and the phone never re-registers (you'll see
`device owner is already set`). `provision.sh` detects this and stops; to reload
as a genuinely fresh device, factory-wipe first:

```bash
./provision.sh --wipe          # guided recovery factory reset
# re-enable USB debugging on the wizard, then:
./provision.sh                 # clean install on the now-fresh device
```

You still wipe + complete the setup wizard manually (steps 0–2) and approve in
the admin (step 6). Rebuild and replace the APK in `phone/kit/` when bumping
`versionCode`. The full manual procedure follows.

## Manual USB load (clean build test)

Use this procedure to wipe a test phone and apply a clean build over USB.
Tested on a Samsung Galaxy S8 (SM-G950U1, Android 9).

### 0. Enable USB debugging (Samsung Galaxy)

USB debugging is off and hidden by default on Samsung devices.

**Unlock Developer options:**
1. **Settings → About phone → Software information**
2. Tap **Build number** 7 times rapidly
3. Enter your PIN when prompted — "Developer mode has been enabled" appears
4. Go back to **Settings** — **Developer options** is now visible near the bottom

**Enable USB debugging:**
1. **Settings → Developer options**
2. Toggle **USB debugging** on
3. Connect USB cable to Mac
4. Dismiss the "Use USB for" sheet — select **Transferring files (MTP)**
5. Dismiss any Samsung File Transfer popup with **OK**
6. Tap **Allow** on the "Allow USB debugging?" dialog that appears on the phone
7. Verify on Mac: `adb devices` — device should show as `device` (not `unauthorized`)

> **Note:** If `adb devices` shows `unauthorized`, run `adb kill-server && adb start-server`
> to force the auth prompt to reappear on the phone.

### 1. Wipe the phone

If the phone is in kiosk mode (Settings locked), use ADB recovery:

```bash
adb devices                  # confirm device appears
adb reboot recovery
```

Navigate to **Wipe data / Factory reset** with volume buttons, confirm with power.
The phone reboots to the Setup Wizard.

If ADB is unavailable, boot to fastboot instead:

```bash
adb reboot bootloader
fastboot -w
fastboot reboot
```

Alternatively, trigger a remote wipe via the management plane (`WipeHandler` responds
to the `wipe` command in `/v1/device-config`) if the device is enrolled and reachable.

### 2. Complete setup wizard

Connect to Wi-Fi. **Skip the Google account sign-in step.** Skip any restore prompt.
Stop when the home screen appears.

### 3. Build and install

```bash
cd phone
./gradlew :app:installDebug \
    -PingestUrl=https://ingest.example.us/v1/bursts
```

Only the ingest URL is needed — site and device ID are both assigned by the server
at enrollment acceptance (see §Provisioning / enrollment below).

### 4. Set Device Owner

Must run before the app fully boots, and only works on a device with no Google accounts:

```bash
adb shell dpm set-device-owner com.dronesensor.app/.admin.DeviceOwnerReceiver
```

Expected output: `Success: Device owner set to package com.dronesensor.app`

### 5. Watch the phone file for enrollment

```bash
adb logcat -s DroneSensorApp EnrollProvisioner DeviceEnroll KeyRotator ConfigPoller SohUploader AudioUploader
```

A field (no-OTP) install files as **pending** within ~90 s of a usable network:

| Log line | Source | Meaning |
|---|---|---|
| `applying build-time provisioning: ...` | DroneSensorApplication | First-launch config applied |
| `kid=<base64url> pem=...` | DeviceEnroll (DEBUG) | Keystore key generated |
| `PENDING: enrollment filed, waiting for admin approval kid=<12>…` | EnrollProvisioner | Filed into the Pending Phones queue |

> **Keep the screen awake during testing** (`adb shell svc power stayon true`).
> The 90 s retry loop runs on a coroutine timer that pauses under Doze, so a
> dark screen stalls enrollment/adoption.

A Knox-OTP install instead auto-accepts and logs `ENROLLED: <CODEWORD>-NNN active`.

### 6. Approve the phone (admin → Pending Phones)

Open the admin **Pending Phones** page (`/pending`). The phone appears with a
**readback** code and self-reported fields (untrusted). To approve:

1. Pick the **site** from the dropdown — it shows `Site (CODEWORD)`, e.g.
   `Camp Lejeune (MESO)`.
2. Optionally type a **name suffix** (e.g. `ROOF`); leave blank to auto-assign
   the next sequential number.
3. Click **Approve**. The server assigns `<CODEWORD>-<NNN>` (or `<CODEWORD>-<SUFFIX>`),
   binds the kid, and mints a key (90-day TTL).

`otp_incident` rows (same OTP, different key — a clone/relay flag) are
**reject-only** and cannot be approved.

### 7. Verify it goes live

Within ~90 s of approval the phone adopts its name and starts streaming:

| Log line | Source | Meaning |
|---|---|---|
| `APPROVED: adopted MESO-001 site=Camp Lejeune` | EnrollProvisioner | Phone learned its assigned name |
| `config: capture_enabled=true (v<N>)` | ConfigPoller | Management plane live |
| `key expires in <~7.7M>s` | KeyRotator | 90-day key acknowledged |
| *(no `AudioUploader … 401`)* | AudioUploader | Bursts accepted (signature auth) |

On the phone's kiosk screen: status flips to green **Streaming**, **Device**
shows `MESO-001`, and **Bursts Sent** climbs. The device then shows up on the
admin **Sensors** page under its site (SoH posts every ~60 s).

### Quick sanity checklist

- [ ] `adb devices` shows the phone before install
- [ ] `dpm set-device-owner` returns `Success`
- [ ] `PENDING: enrollment filed …` (field) or `ENROLLED: <CODEWORD>-NNN active` (Knox OTP) in logcat
- [ ] phone appears on the admin **Pending Phones** page; approve with a site
- [ ] `APPROVED: adopted <CODEWORD>-NNN` + `config: capture_enabled=true` after approval
- [ ] kiosk screen shows green **Streaming** with `Bursts Sent` climbing, no `AudioUploader … 401`

## ⚠️ Status / caveats

- **Deployed on real Galaxy S8 hardware** (GRANITE + MESO fleets). Current build
  **Gen 3.30** — bump `versionCode` **and** `versionName` on *every* phone code
  change (OTA comparison + dashboard depend on it).
- **IoT-free.** `AppConfig.iotEnabled` defaults `false` and `IotHubManager` is
  never started; all management runs over the signed HTTPS paths above.
- Audio is **5-second bursts** now (was 1-second frames on GCP), matching the
  Redis data-plane + archiver design.

## Layout

```
kit/                          prebuilt phone kit, plain debug build
  dronesensor-gen3.<N>-debug.apk   prebuilt app, ingest URL baked in
  provision.sh                one-command USB provisioner (install→owner→watch)
kit_rel/                      hardened kit — R8-obfuscated build (see its README)
app/src/main/kotlin/com/dronesensor/app/
  DroneSensorApplication.kt   first-launch provisioning
  MainActivity.kt             status + installer Wi-Fi UI
  BootReceiver.kt             auto-start on boot
  config/    AppConfig (iotEnabled=false), ProvisioningPayload (ingest/identity)
  identity/  DeviceIdentity (Keystore ES256 key; kid = "Proofmark"),
             EnrollmentProvisioner (Knox OTP first-boot enroll), KeyRotator,
             ConfigPoller (signed POST /v1/device-config: config/OTA/commands),
             DeviceJws / Es256Jws (compact JWS signing -> X-Device-JWS)
  iot/       IotHubManager, Provisioning, DeviceCommand (legacy, gated off — never started)
  update/    OtaUpdater, OtaState, OtaInstallReceiver   (config-driven APK OTA)
  stream/    AudioUploader (signed HTTPS->ingest), FlacEncoder, ReconnectPolicy, models
  audio/     AudioCaptureService (integration center), producer, watchdog
  health/    DeviceHealthSnapshot (JSON SoH), SohUploader (60s -> signed POST /v1/soh)
  location/  LocationProvider (LocationManager, no Play Services)
  setup/     ConnectivityMonitor/Watchdog, ConnectionPhase, WifiSetupHelper
  admin/     DeviceOwnerReceiver, KioskController, WipeHandler
```
