# Drone Sensor — phone app (Azure)

Android dedicated-device sensor app, ported from the GCP build to the Azure
design. The capture pipeline, kiosk/Device-Owner hardening, connectivity
watchdog, and installer Wi-Fi flow carry over; the **cloud integration is
rebuilt** around IoT Hub, and **push updates (OTA)** are added.

## Two planes (mirrors the backend)

```
                 ┌── management ──▶ Azure IoT Hub (MQTT)
phone ───────────┤      • SoH telemetry (D2C, 60s)
                 │      • commands: wipe / set-state / reboot (direct method or C2D)
                 │      • twin desired: config push + OTA descriptor
                 │      • twin reported: version, state, OTA status
                 │
                 └── data ───────▶ HTTPS POST 5s FLAC bursts ──▶ ingest ──▶ Redis stream
```

- **Management — IoT Hub.** `iot/IotHubManager` provisions via DPS
  (`iot/Provisioning`, symmetric key) on first run, caches the hub connection
  string, then connects over MQTT. No audio ever crosses this plane.
- **Data — HTTPS ingest.** `stream/AudioUploader` encodes each 5-second burst
  to FLAC and POSTs it (metadata in headers, FLAC in the body) to the ingest
  endpoint, which `XADD`s it to the Redis stream. This is the production analog
  of the simulator's direct Redis write — real phones never reach Redis.

## Push updates (OTA)

`update/OtaUpdater` is driven by IoT Hub **twin desired properties**:

```json
"desired": {
  "ota": {
    "versionCode": 2,
    "versionName": "Gen 3.2",
    "url": "https://<acct>.blob.core.usgovcloudapi.net/apks/app-3.2.apk?<SAS>",
    "sha256": "<hex>"
  },
  "config": { "ingestUrl": "https://...", "ingestToken": "..." }
}
```

When `versionCode` exceeds the installed build, the app downloads the APK from
Blob storage, verifies the sha256, and installs it:
- **Device Owner (kiosk phones): silent install** via `PackageInstaller`.
- Otherwise: an operator-confirmed install (`OtaInstallReceiver` surfaces the
  prompt).

Each phase (downloading / verifying / installing / installed / failed) is
reported back via twin reported properties. No Google Play / Android Management
API / ADU dependency — fits Gov/airgapped deployment, and reuses the Blob
storage already in the stack.

## Provisioning

Build-time (gradle `-P`, baked into BuildConfig, applied once via
`ProvisioningPayload`), or later by QR / twin:

```bash
./gradlew :app:installDebug \
    -PdpsIdScope=0ne00ABCDEF -PdpsSymmetricKey=<base64> \
    -PingestUrl=https://ingest.example.us/v1/bursts -PingestToken=<token> \
    -Psite=Patrick -PsiteLabel="Patrick (emulator)" -PdeviceId=PHONE-PATRICK-001
```

Provide either DPS (`dpsIdScope` + `dpsSymmetricKey`) **or** a direct
`iotHubConnectionString`. Make the app Device Owner on factory-fresh hardware:

```bash
adb shell dpm set-device-owner com.dronesensor.app/.admin.DeviceOwnerReceiver
```

## ⚠️ Status / caveats

- **Not compiled in this environment** (no Android SDK/device here). It is a
  faithful, reviewable port — expect to resolve a few **Azure IoT SDK 2.x
  callback signatures** on the first real Gradle build (the twin/method/message
  callback surface shifts across SDK minors; the touch points are isolated in
  `iot/IotHubManager` and `iot/Provisioning`, flagged with NOTE comments).
- **The ingest service is a separate backend piece** (not yet built). The app
  posts to `ingestUrl`; the service that authenticates the device and writes
  the burst to Redis is TODO. Until it exists, the data plane has nowhere to
  land — management/OTA can be exercised independently against a real hub.
- Audio is **5-second bursts** now (was 1-second frames on GCP), matching the
  Redis data-plane + archiver design.

## Layout

```
app/src/main/kotlin/com/dronesensor/app/
  DroneSensorApplication.kt   first-launch provisioning
  MainActivity.kt             status + installer Wi-Fi UI
  BootReceiver.kt             auto-start on boot
  config/    AppConfig, ProvisioningPayload (v2: DPS/ingest/OTA)
  identity/  DeviceIdentity (Keystore EC root; DPS X.509-ready)
  iot/       IotHubManager, Provisioning (DPS), DeviceCommand, ConnectionStatus
  update/    OtaUpdater, OtaState, OtaInstallReceiver   (twin-driven APK OTA)
  stream/    AudioUploader (HTTPS->ingest), FlacEncoder, ReconnectPolicy, models
  audio/     AudioCaptureService (integration center), producer, watchdog
  health/    DeviceHealthSnapshot (JSON SoH), HealthReporter (60s -> IoT Hub)
  location/  LocationProvider (LocationManager, no Play Services)
  setup/     ConnectivityMonitor/Watchdog, ConnectionPhase, WifiSetupHelper
  admin/     DeviceOwnerReceiver, KioskController, WipeHandler
```
