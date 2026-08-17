# Glossary — codenames & where they live

Single source of truth for the project's codenames (many are whiskey-themed). Each row gives the
plain-English meaning, the component that owns it, and — critically for a production/interop handoff —
**whether the name is baked into persisted data or the external TAK/CoT feed**. Keep this current when a
codename is added, renamed, or retired.

> **Handoff rule of thumb:** codenames marked **PROD-FACING** appear in persisted detection records,
> device IDs, or the external TAK feed — an outside consumer sees them. Those must be rationalized (or
> deliberately accepted) before any external handoff. Names marked **internal** are safe nicknames.

## The platform (umbrella name)

| Codename | Plain meaning | Owner / where | Prod-facing? |
|---|---|---|---|
| **Bourbon Trail** (**BT**) | The whole Azure Government pipeline/system — ingest → Angels Envy → GANON → detections → TAK/admin. The umbrella codename for this repo's cloud + device build. | entire repo (Azure deploy) | internal — platform nickname; not baked into detection records or the TAK feed |

## Detectors / models / validators

| Codename | Plain meaning | Owner / where | Prod-facing? |
|---|---|---|---|
| **Angels Envy** | Stage-1 YAMNet drone detector (16 kHz, high-recall gate) | `detector/` (`MODEL_NAME` default `angels-envy`) | **PROD** — persisted as `model_name` on every detection; in TAK CoT remarks |
| **Triple Oak** | Angels Envy + the −50 dBFS RMS loudness floor; used as `model_version` | `detector/config.py` (`MODEL_VERSION` default `triple-oak`) | **PROD** — persisted `model_version`; in CoT remarks |
| **GANON** (v4/v6/v6p/v7) | Stage-2 validator engine (spectrogram template-match + RandomForest gate) | `validator/` (`GANON_V4_NAME` default `ganon-v6p`) | **PROD** — persisted `validator` value; `ganon_correlation` is a permanent schema field |
| **Phantom** | The prod quad validator (GANON v6p) | `VALIDATOR_GANON_V4_NAME=Phantom`, set live | **PROD** — verified 2026-08-11: `validator=Phantom` is the most common persisted value (6,609 in 30 d). The old "code writes ganon-v6p" drift note is resolved |
| **Specter** | **Phantom at 16 kHz** — same GANON validator, 16 kHz-only branch (comparison, never feeds TAK). **TEMPORARILY RETIRED 2026-08-13 and NOT well tested — do not treat its output as a quality signal.** Both apps still run at 1 replica on Jul-14/Jul-21 revisions (logically retired, not scaled down) | `detector-16k` / `validator-specter` → `detections_specter` | **RETIRED (temporary)** — persisted `validator=Specter` off the main `detections` stream |
| **Kilo Lani** ("kilo") | FORMER spectrogram-CNN validator backend / 8k comparison detector ("Argos sensor" model). **RETIRED** — 8k app deleted 2026-07-12, code removed 2026-08-13 | historical records only | **RETIRED** — the backend no longer exists, so no new `validator=kilo` can be written; old records keep the label |
| **Navi** | **Current** OWA/Shahed detector (GANON-family), publishes straight to `detections`, no validator stage. Runs as a middle-tool split with `navi-assembler` (150 s windows) | `detector-owa` on `navi_windows`; `navi/` | **PROD** — persisted `validator=navi-direct` / `model_name=navi` (1,858 in the last 30 d) |
| **Thrifty** | FORMER OWA detector (ONNX YAMNet). **RETIRED 2026-08-07**, replaced by Navi (code removed 2026-08-13); `MIRROR_VALIDATORS` narrowed to `{navi-direct}` | residual refs + historical records | **PROD (historical)** — `validator=thrifty-direct` persists on 2,823 records in the last 30 d; do not reuse the label |
| **Poe** | FORMER name of Navi during development (renamed before deployment) | residual refs only | internal — verify no `validator=poe` in records |

## Phone / edge apps

| Codename | Plain meaning | Owner / where | Prod-facing? |
|---|---|---|---|
| **Bonded** | Cloud-streaming Android sensor app (signs every burst) | `phone/` (`com.dronesensor.app`) | internal — its codeword-prefixed device IDs are what leak, not "Bonded" |
| **Stillhouse** | Sibling Android app that runs the detector ON-DEVICE, silent until it detects | `stillhouse/` (`com.stillhouse.sensor`) | internal — its edge detections carry `validator=Cask` |
| **Cask** | The `validator` label stamped on Stillhouse's on-phone edge detections | `stillhouse/.../StillhouseConfig.kt` (`EDGE_VALIDATOR_NAME`) | **PROD** — persisted `validator=Cask` on `detections`, flows to TAK |

## Site codewords (device-id prefixes)

A phone's device id is `<CODEWORD>-<NNN>` — the real site name is never embedded. **The map is DUPLICATED**
in `ingest/src/ingest/codewords.py::SITE_CODEWORDS` and `admin/src/admin/site.py::SITE_CODEWORDS`
("keep in sync", no shared import — see the drift-guard test). All are **PROD-FACING**: the codeword is the
persisted `device_id` prefix and the **TAK CoT callsign**, and the enforcement prefix in
`INGEST_ENFORCE_SIGNED_PREFIXES`.

| Codeword | Real site |
|---|---|
| **PATRICK** | Patrick SFB (R&D/test fleet — was GRANITE until 2026-07-15) |
| **LEJEUNE** | Camp Lejeune (was MESO — "Camp" dropped; site name unchanged) |
| **BENCH** | R&D |

⚠ Verified against `ingest/src/ingest/codewords.py` on 2026-08-11: the map is now
**exactly these three**. **GRANITE, IRONWOOD, COOPER and MESO are no longer in the
map** — they may still appear as prefixes on historical `device_id`s and in old TAK
callsigns, so treat them as read-only legacy, not as live routing.

## Device-signing terms

| Codename | Plain meaning | Where | Prod-facing? |
|---|---|---|---|
| **Barrel Proof** | The signed transport protocol (ES256 compact JWS in `X-Device-JWS`, binds audio via `audio_sha256`) | ingest enrollment/verify | internal — the wire artifact is header `X-Device-JWS`, not "barrel proof" |
| **Rickhouse** | The enrollment service (`/v1/enrollment/*`) | `ingest/.../enrollment.py` | internal |
| **White Dog** | A pending/un-approved phone in the enrollment queue (admin "Pending Phones") | admin `/pending` | internal |
| **Proofmark** | Device fingerprint (`kid` = base64url(SHA-256(SPKI))) | phone + Cosmos `device_keys` | internal-persisted as `kid`; not on TAK |

## Magnetometer

| term | meaning |
|---|---|
| **mag frame** | one magnetometer capture: 3-axis @ 50 Hz, int16 at 0.01 µT/LSB, ~61.7 s per frame, drained on the device's SoH heartbeat. Stored VERBATIM under `mag/<SENSOR>/…` with a `.json` manifest sidecar — the body alone is undecodable |
| **`mag-i16-flac` / `mag-i16-gz`** | the two PERMANENT frame codecs (planar / interleaved). gz is the runtime fallback a handset emits when its MediaCodec FLAC encoder faults. Dispatch on `codec`, never sniff |
| **mag anomaly** | a contiguous run of samples whose horizontal residual (field minus rolling-median baseline) exceeds the noise floor — one event in Cosmos `mag_anomalies`: sensor, time, duration, peak, azimuth |
| **railed** | a dead magnetometer pinned at the int16 limit (±327.67 µT). Reads as a perfectly QUIET site, because constant samples give a zero residual. EP0EA |
| **gapped** | a frame whose samples aren't evenly spaced across `duration_ms` — a missed drain, so per-sample times can't be reconstructed. EJ0E0, EP0F9, BENCH-018 |
| **hard-iron offset** | a large but GENUINE field offset from ferrous mounting near the sensor (EP0E5 69.9 µT, GW0DD 87.2 µT). Not a fault; must keep detecting |

## Side tools / program names

| Codename | Plain meaning | Where | Prod-facing? |
|---|---|---|---|
| **Argos** | Overarching program name; also the Shaw data source (ENSCO/QST) and the `origin=argos` tag | `tools/argos_backfill/`, station IDs `ARGOS-SH###` | **PROD** — `origin=argos` persisted; `ARGOS-SH###` are persisted `device_id` + TAK callsign |
| **Bloodhound** | Multi-sensor track-fusion service (offline side tool) | `tracker/` | internal — not in `detections`, not in TAK |

## Sim / test fixtures (whiskey-themed)

| Codename | Plain meaning | Where | Prod-facing? |
|---|---|---|---|
| **BLANTONS** | Fake simulator phone fleet (`BLANTONS-NNN`) | `tools/simulator/.../fixtures.py` | test-only — bursts carry `origin=sim` (1 h TTL), quarantined by origin |
| **Buffalo Trace** | (a) real site codeworded COOPER; (b) the simulator's fake distillery location | `tools/simulator/`, `SITE_CODEWORDS` | dual-use — the COOPER site meaning is PROD |
| **HNL01 / GOV-\<group\>-\<hash\>** | Gov/Honolulu synthetic station ids | `gov_receiver/receiver.py` | **PROD** — persisted `device_id` + TAK callsign |
