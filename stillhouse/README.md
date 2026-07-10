# Stillhouse — edge-detection acoustic sensor

A **new, standalone** Android sensor app, sibling to [`../phone`](../phone) (Bonded).
Where Bonded streams every 5 s burst to the cloud and lets the cloud cascade
decide, **Stillhouse runs the detector on the phone** and stays silent until it
has something — the distilling happens on-site. Separate `applicationId`
(`com.stillhouse.sensor`), separate OTA lineage (`SH <major>.<versionCode>`),
separate codeword. It never overwrites or OTAs over Bonded.

## What it does

```
 mic ─48k→16k antialias─▶ RingBuffer (10 min RAM, PCM16, never on disk)
                              │
                              ├─▶ DetectorHarness: score newest 8.2 s every 4.1 s
                              │      (REAL GANON v6p via embedded CPython/Chaquopy —
                              │       the actual ganon-v4 detect(), numerically
                              │       identical to the cloud validator)
                              ▼
                          Distiller (event state machine)
                              │  on fire:  DETECTION message (priority) + request
                              │            audio from firstDetection−60 s
                              │  every 30s while active: STILL_ACTIVE ("still seeing it")
                              │  on 60 s silence: CLEARED + finalize audio to
                              │            lastDetection+60 s
                              ▼
       EventUploadQueue ──priority──▶ /v1/detections  (signed detection messages)
              │        ──audio lane──▶ /v1/segments     (event 5 s FLAC, spooled;
              │                                          bypasses detector/voice)
              └── EncryptedSpool: AES-GCM on disk when the link is slow; drain
                  oldest-first; drop-oldest past cap (low-bandwidth resilience)
```

Outside an event, **nothing but SoH leaves the phone**. Audio lives only in the
RAM ring until a detection earns its upload; the only audio ever written to disk
is the encrypted uplink spool during a low-bandwidth outage.

## Design decisions (from the spec)

| Requirement | How |
|---|---|
| Same connection/identity logic as Bonded | Barrel Proof signing, enrollment→pending→adopt codeword, KeyRotator, ConfigPoller, SohUploader — **ported** (see below) |
| Audio in a phone ring buffer | [`audio/RingBuffer.kt`](app/src/main/kotlin/com/stillhouse/sensor/audio/RingBuffer.kt) — 10 min RAM, time-addressed, pre-roll always resident |
| Regular SoH heartbeats | service SoH loop (60 s), same schema as Bonded + `edgePhase`/`spoolBytes` |
| GANON on phone | [`detect/GanonChaquopyDetector.kt`](app/src/main/kotlin/com/stillhouse/sensor/detect/GanonChaquopyDetector.kt) + [`ganon_bridge.py`](app/src/main/python/ganon_bridge.py) — the REAL ganon-v4 via embedded CPython (native `cpp/` placeholder is the fallback) |
| Sliding window = ½ Specter's window | `WINDOW_MS=8200`, `HOP_MS=4100` ([`StillhouseConfig`](app/src/main/kotlin/com/stillhouse/sensor/StillhouseConfig.kt)) |
| Detection → message | [`event/EventMessage.kt`](app/src/main/kotlin/com/stillhouse/sensor/event/EventMessage.kt) + [`net/DetectionSender.kt`](app/src/main/kotlin/com/stillhouse/sensor/net/DetectionSender.kt) |
| Audio window −60 s … +60 s after last | [`event/Distiller.kt`](app/src/main/kotlin/com/stillhouse/sensor/event/Distiller.kt) + [`EventAudioPump`](app/src/main/kotlin/com/stillhouse/sensor/event/EventAudioPump.kt) |
| Detection messages take priority | [`net/EventUploadQueue.kt`](app/src/main/kotlin/com/stillhouse/sensor/net/EventUploadQueue.kt) — priority lane before audio lane |
| Encrypted on disk in low bandwidth | [`net/EncryptedSpool.kt`](app/src/main/kotlin/com/stillhouse/sensor/net/EncryptedSpool.kt) — Keystore AES-256-GCM |
| "Still seeing a drone?" (~30 s) | `STILL_ACTIVE` message every `STILL_ACTIVE_MS=30000` while an event is active |
| Edge detections fire TAK | tagged validator **`Cask`**, distinct from cloud Phantom/Specter; server routes to `detections` → tak_publisher |

The single 60 s constant (`POSTROLL_S`) does double duty: it's both the silence
that declares an event over **and** the audio tail after the last detection.

## Message schemas

Detection messages are signed ES256 JWS (schema `detection`) POSTed to
`/v1/detections`. Three kinds, all carrying `event_id` so the cloud stitches one
track:

```jsonc
// DETECTION (first fire — fires TAK)
{ "v":1, "type":"detection", "kind":"detection", "event_id":"evt-…",
  "validator":"Cask", "device_id":"…", "captured_ms":…,
  "correlation":0.71, "prob_tp":0.83, "freq_band_hz":142.0, "latitude":…, "longitude":… }

// STILL_ACTIVE (every 30 s while the event continues)
{ …, "kind":"still_active", "peak_correlation":0.68, "hits_in_interval":6,
  "first_detection_ms":…, "last_detection_ms":… }

// CLEARED (60 s of no detection)
{ …, "kind":"cleared", "first_detection_ms":…, "last_detection_ms":…, "duration_s":74 }
```

Event audio uses the signed **`/v1/segments`** endpoint (same JWS contract as
`/v1/bursts`), which routes to the `audio_segments` ring — an archiver-only path
that **bypasses the detector, Specter, resampler, and voice gate** (this audio
was already detected on-device). The archiver stores it verbatim with voice-strip
disabled. Both `/v1/detections` and `/v1/segments` are **built** (server side, see
below).

## What's built here vs ported vs stubbed

- **Built fresh (the novel edge logic):** `StillhouseConfig`, `audio/RingBuffer`,
  `audio/RingCapture`, all of `detect/`, all of `event/`, `net/DetectionSender`,
  `net/AudioBurstSender`, `net/EventUploadQueue`, `net/EncryptedSpool`,
  `StillhouseService`, `StillhouseApplication`, `MainActivity`, the receivers,
  and the native `cpp/`.
- **Ported verbatim from Bonded** (identity, crypto, enrollment, key rotation,
  config polling, SoH, kiosk, OTA, WiFi/setup, TLS, time, location): produced by
  **`tools/port_shared.sh`** — a one-way namespace copy, NOT a hand-retype, so
  fixes to Bonded's shared code flow here by re-running it. **Run it before the
  first build.**
- **The detector is REAL GANON (Chaquopy).** `detect/GanonChaquopyDetector.kt` +
  `app/src/main/python/ganon_bridge.py` run the actual `jwehlen-cell/ganon-v4`
  `GanonDetector(...).detect(pcm16, sr)` in embedded CPython — the same matcher the
  cloud validator runs, so a phone decision equals a cloud decision. The native
  `cpp/` matcher is a **fallback placeholder** (`DETECTOR_BACKEND="native"`);
  GANON is the default.

### On-device GANON — matcher in Python, gate in numpy
The ganon-v4 package is **staged, not committed** (proprietary, like
`validator/ganon_v4_pkg`) by `tools/stage_ganon.sh` into
`app/src/main/python/ganon_pkg/` (gitignored). Chaquopy (`com.chaquo.python` 16.1)
embeds CPython and pip-installs only **numpy / scipy / scikit-image** for
arm64/armv7/x86_64 — the packages GANON's **matcher** needs
(`scipy.signal.spectrogram`, `skimage.feature.match_template`).

The **TP/FP gate does NOT use scikit-learn on-device.** Chaquopy caps sklearn at
1.3.2 (can't load the gate's 1.8.0 joblib pickle) and has no onnxruntime wheel. So
we ship the gate's *structure*: `tools/export_gate.py` (run where sklearn 1.8.0
exists) flattens the `SimpleImputer → RandomForest(300)` into `gate_rf.npz`, and
[`ganon_gate_np.py`](app/src/main/python/ganon_gate_np.py) evaluates it in **pure
numpy**, monkeypatched into GANON's gate seam (`ganon_bridge._install_numpy_gate`)
so `detect()` is otherwise unchanged.

**Validated bit-exact:** `export_gate.py` refuses to emit a gate whose numpy
`predict_proba` differs from sklearn's (max |ΔP(TP)| < 1e-9 over 2000 rows incl.
NaN); and end-to-end on the Shaw known-positive fixtures the numpy gate reproduces
`detect()`'s `fired` + `prob_tp` with **max |ΔP(TP)| = 0** (e.g. 0.803/0.897/0.837,
identical to sklearn). The device needs **no sklearn, no joblib, no onnx** — only
numpy/scipy/scikit-image.

> ⚠ **Remaining build-time gate:** Chaquopy's numpy/scipy/scikit-image are older
> than desktop (1.26/1.8/0.18 vs 2.x/1.18/0.26). The gate is version-independent
> (our numpy code + exported trees), but re-run the **matcher** fixture parity on
> the Chaquopy stack before field use — `match_template`/`spectrogram` are stable
> APIs so the risk is low, but confirm. `ganon_cli_v4.py` imports cleanly on
> Android (numpy + scipy at module top; sklearn/joblib guarded, Qt/obspy lazy).

## Build — both APKs (USB + Knox)

One script stages everything and assembles both distributions. Run on a machine
with the **Android SDK (platform 34) + NDK** and **`python3.10`** on PATH
(Chaquopy's buildPython; 3.10 is the version its numpy/scipy/scikit-image wheels
cover for arm64/x86_64):

```bash
cd stillhouse
tools/build_apks.sh "https://<ingest-fqdn>/v1/bursts"
#  -> kit/dronesensor-sh<N>-usb.apk           (standard flavor, USB/ADB provisioning)
#  -> kit_knox/connectivity-agent-sh<N>.apk   (knox flavor, Knox Mobile Enrollment)
```

It runs `port_shared.sh` (Bonded infra) + `stage_ganon.sh` (real GANON) then
`assembleStandardRelease` + `assembleKnoxRelease` (`-PdebugSign` = shared debug
key, interim; provide `keystore.properties` for a real release key). The two
flavors mirror phone/: **standard** = the USB kit; **knox** = separate
`applicationId` (`com.connectivity.agent`) + innocuous label for Knox MDM.

> **Verified on real hardware.** Both APKs build, and `GanonOnDeviceTest`
> (`connectedAndroidTest`) runs the real GANON stack on a physical Galaxy S8
> (Android 9): a known Shaw positive fires at `prob_tp=0.8967` — **identical to the
> cloud** — and silence stays quiet. So the older on-device numpy/scipy/skimage
> reproduce the cloud decision exactly. Bonded's `setup/` WiFi-recovery is a
> Phase-2 port (pulls the `iot/` package).

## Provision a device (USB)

`tools/provision.sh` (copied beside each APK by the build) is a one-command
USB/ADB provisioner — auto-detects the flavor from the APK, installs it, sets
**Device Owner** (`<applicationId>/com.stillhouse.sensor.admin.DeviceOwnerReceiver`
— the class is the code namespace for *both* flavors), grants mic+location, and
watches logcat until it enrolls.

```bash
cd stillhouse/kit        # or kit_knox
./provision.sh           # clean install on a FACTORY-FRESH device (no Google acct)
./provision.sh --update  # push a new build, keep Device Owner + identity (no wipe)
./provision.sh --wipe    # guided factory reset (required to reload a Device Owner)
```

On **PENDING**, approve the device in admin → *Pending Phones* (pick a site; it
adopts `<CODEWORD>-NNN` in ~90 s). A Knox-OTP device auto-accepts and logs
**ENROLLED**. App label on the device is "Acoustic Monitor". Device Owner can't be
adb-removed, so reloading a provisioned device needs `--wipe`.

## G8 feasibility (acknowledged; new fleet is the target)

Real GANON via Chaquopy is **Python numerics on a 2017 SoC** — heavier than a
native port, so the G8 is the pessimistic case. The `DetectorHarness` always
scores the *latest* window and never backlogs, so a slow `detect()` under thermal
throttle degrades to a longer effective hop rather than falling behind. Heavy
continuous power draw on old hardware is accepted (field devices are new, where
this is comfortable). **The bench to run:** `detect()` latency + thermal on a G8;
if it can't hold ~4.1 s, either lengthen `HOP_MS` on the G8 fleet or fall back to
`DETECTOR_BACKEND="native"` there while the new fleet runs full GANON.

## Server side (BUILT — additive, never breaks the Gen 3 fleet)

The cloud paths Stillhouse needs are implemented in `ingest/` + `archiver/`:
1. **`POST /v1/detections`** — verifies the signed detection JWS (same Barrel
   Proof path as `/v1/soh`), writes to the `detections` stream (→ tak_publisher
   → TAK) with `validator=Cask`, and mirrors to Cosmos `detections` (→ admin).
   `detection`/`still_active` refresh the CoT track; `cleared` closes the admin
   row. One evolving Cosmos doc per `event_id`. (`ingest/detections.py`,
   `/v1/detections` in `app.py`.)
2. **`POST /v1/segments`** — pre-vetted event audio → the `audio_segments` ring,
   which **only the archiver consumes** (bypass-by-construction). The archiver
   reads it as a second stream and archives it with voice logic disabled
   (`SEGMENTS_STREAM` env, off by default so the new image is a no-op until
   enabled). (`ingest` `/v1/segments`, `archiver/consumer.py` + `main.py`.)
3. **Cask label — DONE** (admin `_validator_label` maps `cask` → **Cask**,
   deployed). **Still TODO:** a Stillhouse site-codeword prefix in
   `INGEST_ENFORCE_SIGNED_PREFIXES` when the fleet gets its own site (a test unit
   enrolled at R&D/BENCH is already covered by `BENCH-`).

The cloud paths are **deployed**: ingest `edge-detections-v1` (`/v1/detections` +
`/v1/segments` live) + archiver `segments-v1` (`ARCHIVER_SEGMENTS_STREAM=audio_segments`).

## Phases / what's left

1. **Build + bench** — assemble both APKs on a toolchain machine
   (`tools/build_apks.sh`); resolve the Chaquopy wheel pins (esp. sklearn 1.8.0);
   bench GANON `detect()` latency + thermal on the target hardware; confirm
   on-device parity against the frozen fixtures.
2. **On-device end-to-end** — enroll → detect (real GANON) → detection message
   (TAK + admin `Cask`) → event audio (`/v1/segments` → archive).
3. **Field hardening** — port Bonded's `setup/` WiFi-recovery/kiosk into the
   service + activity.
4. **Pack delivery** — swap the template bank / gate via signed `/v1/device-config`.
