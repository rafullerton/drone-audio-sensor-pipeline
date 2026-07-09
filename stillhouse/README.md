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
                              │      (Specter = on-device GANON v6p, native matcher
                              │       + ONNX TP/FP gate)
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
| GANON + Specter on phone | [`detect/`](app/src/main/kotlin/com/stillhouse/sensor/detect) — native matcher (`cpp/`) + ONNX gate ([`TpFpGate`](app/src/main/kotlin/com/stillhouse/sensor/detect/TpFpGate.kt)) |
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
- **Stubbed pending Phase 1:** `cpp/specter_matcher.cpp` ships a placeholder
  (harmonic-autocorrelation proxy) so the whole chain runs end to end; the real
  GANON STFT+template port + the ONNX gate export are the first work item and
  must reproduce the frozen fixtures before field use (see below).

## Build

```bash
cd stillhouse
tools/port_shared.sh                       # copy Bonded's shared infra into the namespace
./gradlew :app:assembleStandardRelease -PdebugSign \
  -PingestUrl="https://…/v1/bursts"        # same interim debug-signing as kit_rel
```

> **Not compiled in this environment** (no Android SDK/native toolchain here),
> exactly like Bonded's own port — expect a first-compile shakeout. Bonded's
> `setup/` WiFi-recovery files are **deliberately NOT ported yet** (they pull in
> the `iot/` package and are Activity-driven); field WiFi recovery is a Phase-2
> item that ports `setup/*` + `iot/ConnectionStatus` and wires them into the
> service/activity.

## Detector assets (bake before shipping)

Place under `app/src/main/assets/specter/`:
- `templates_shaw_drones_2temps.bin` — the Specter template bank, flattened from
  the `.npz` the cloud uses (`validator/ganon_v4_pkg/templates_shaw_drones_2temps.npz`).
- `ganon_tp_fp_gate.onnx` — the TP/FP model exported via skl2onnx/onnxmltools
  (`zipmap=False`). This is the "named pack" idea from the GANON-merge plan,
  delivered on-device; Phase 4 makes it updatable via signed config.

## G8 feasibility (acknowledged, designed for)

The 2017 Galaxy S8 can run this **only because the matcher is native** — the
`DetectorHarness` always scores the *latest* window and never backlogs, so a slow
`score()` under thermal throttle degrades to a longer effective hop instead of
falling behind. Heavy continuous power draw on old hardware is accepted (field
devices are new). Phase 1's first task is a G8 bench of `score()` latency +
thermal to confirm the native path holds the 4.1 s budget.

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
3. **Still TODO:** admin/TAK `Cask` label (the `_validator_label` filter exists —
   add `Cask`), and a Stillhouse site-codeword prefix in
   `INGEST_ENFORCE_SIGNED_PREFIXES` (same as adding any site).

## Phases

1. **G8 detector spike** — real native GANON/Specter `score()`, bench + thermal,
   ONNX gate export, **fixture parity** against
   `data/examples/{shaw_known_positives_2026-06-19,quiet_room_patrick_2026-06-12}`.
2. **Field hardening** — wire the ported WiFi-recovery/kiosk into the service +
   activity; on-device end-to-end (enroll → detect → message → event audio).
3. **Cloud** — the `/v1/detections` endpoint + admin/TAK `Cask` label.
4. **Pack delivery** — template/gate updates via signed `/v1/device-config`.
