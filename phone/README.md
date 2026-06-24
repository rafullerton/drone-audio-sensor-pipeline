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
- **Data — HTTPS ingest.** `stream/AudioUploader` encodes each 5-second burst
  to FLAC and POSTs it (metadata in headers, FLAC in the body) to the ingest
  endpoint, signing the burst with an ES256 compact JWS in the `X-Device-JWS`
  header (`audio_sha256` binds the body). Ingest `XADD`s it to the Redis stream.
  This is the production analog of the simulator's direct Redis write — real
  phones never reach Redis. Phones (device-id prefix `GRANITE-`) **must** carry a
  valid signature (`INGEST_ENFORCE_SIGNED_PREFIXES=GRANITE-`); token-auth feeders
  are exempt.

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
On first boot `EnrollmentProvisioner` reads a Knox managed-config OTP
(`RestrictionsManager` restriction `enrollment_otp`), generates its Keystore
key, and enrolls (`POST /v1/enrollment/challenge` -> `register`):

- **Knox batch OTP** is auto-accepted.
- **Field / no-OTP** devices land as **manual approval** (admin "Pending Phones"
  page).

Build-time config (gradle `-P`, baked into BuildConfig via `ProvisioningPayload`)
supplies only the ingest URL — site and device name are assigned server-side:

```bash
./gradlew :app:installDebug \
    -PingestUrl=https://ingest.example.us/v1/bursts
```

`versionName` follows the "Gen 3.X" scheme. Make the app Device Owner on
factory-fresh hardware:

```bash
adb shell dpm set-device-owner com.dronesensor.app/.admin.DeviceOwnerReceiver
```

## Manual USB load (clean build test)

Use this procedure to wipe a test phone and apply a clean build over USB.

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

### 5. Verify enrollment in logcat

```bash
adb logcat -s DroneSensorApp EnrollmentProvisioner DeviceIdentity ConfigPoller SohUploader
```

Successful enrollment produces these signals in order:

| Log line | Source | Meaning |
|---|---|---|
| `applying build-time provisioning: ...` | DroneSensorApplication | First-launch config applied |
| `kid=<base64url> pem=...` | DeviceIdentity (DEBUG) | Keystore key generated |
| `ENROLLED: GRANITE-PATRICK-001 active kid=<12chars>…` | EnrollmentProvisioner | Server accepted OTP, assigned device ID |
| `config: capture_enabled=true (v<N>)` | ConfigPoller | Management plane live |
| *(SoH POST every ~60s, no failure log)* | SohUploader | Signed health reports landing |

The device ID (`GRANITE-PATRICK-001`, `GRANITE-PATRICK-002`, …) is assigned
server-side by the enrollment service and returned in the Azure-signed register
response — it is **not** baked into the build.

If the OTP managed-config was not pushed (field install without Knox), enrollment
lands as `STATUS_PENDING` and the admin must approve via the Pending Phones page
before the management plane becomes active.

### Quick sanity checklist

- [ ] `adb devices` shows the phone before install
- [ ] `dpm set-device-owner` returns `Success`
- [ ] `ENROLLED: GRANITE-<SITE>-<N> active kid=…` appears in logcat
- [ ] `config: capture_enabled=` appears within ~5s of enrollment
- [ ] No `SoH upload failed:` warnings after the first 60s

## ⚠️ Status / caveats

- **Not compiled in this environment** (no Android SDK/device here). It is a
  faithful, reviewable port.
- **IoT-free.** `AppConfig.iotEnabled` defaults `false` and `IotHubManager` is
  never started; all management runs over the signed HTTPS paths above.
- Audio is **5-second bursts** now (was 1-second frames on GCP), matching the
  Redis data-plane + archiver design.

## Layout

```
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
