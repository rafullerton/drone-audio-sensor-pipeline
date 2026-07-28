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
| **Phantom** | Human nickname for GANON v6p (the prod validator) | comment/doc only | internal — ⚠ README says `validator="Phantom"` but code writes `ganon-v6p` (drift) |
| **Specter** | Parallel 16 kHz-only detector/validator branch (comparison, never feeds TAK) | `detector-16k` / `validator-specter` → `detections_specter` | **PROD (admin-only)** — persisted `validator=Specter` off the main `detections` stream |
| **Kilo Lani** ("kilo") | Spectrogram-CNN validator backend / 8k comparison detector ("Argos sensor" model) | `validator/kilo_validator.py`, `models/Kilo_Lani_v9_*.keras` | **PROD (conditional)** — persists `validator=kilo` if the kilo backend runs. 8k path is currently PARKED |
| **Thrifty** | OWA/Shahed detector (ONNX YAMNet), publishes straight to `detections`, no validator | `detector` `PRIMARY_MODEL=thrifty`, `models/thrifty_*.onnx` | **PROD** — persisted `validator=thrifty-direct` provenance marker |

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
| **GRANITE** | Patrick SFB |
| **IRONWOOD** | Shaw |
| **COOPER** | Buffalo Trace |
| **MESO** | Camp Lejeune |
| **BENCH** | R&D |

## Device-signing terms

| Codename | Plain meaning | Where | Prod-facing? |
|---|---|---|---|
| **Barrel Proof** | The signed transport protocol (ES256 compact JWS in `X-Device-JWS`, binds audio via `audio_sha256`) | ingest enrollment/verify | internal — the wire artifact is header `X-Device-JWS`, not "barrel proof" |
| **Rickhouse** | The enrollment service (`/v1/enrollment/*`) | `ingest/.../enrollment.py` | internal |
| **White Dog** | A pending/un-approved phone in the enrollment queue (admin "Pending Phones") | admin `/pending` | internal |
| **Proofmark** | Device fingerprint (`kid` = base64url(SHA-256(SPKI))) | phone + Cosmos `device_keys` | internal-persisted as `kid`; not on TAK |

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
| **Stagg** | FORMER name of the Thrifty OWA detector (renamed 2026-07-06) | residual refs only | near-dead — verify no `validator=stagg` in old records |
| **HNL01 / GOV-\<group\>-\<hash\>** | Gov/Honolulu synthetic station ids | `gov_receiver/receiver.py` | **PROD** — persisted `device_id` + TAK callsign |
