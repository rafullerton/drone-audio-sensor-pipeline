# Drone Audio Sensor — Azure (source of truth)

> This file is the canonical architecture reference for this repo. Read it first.
> It is an **Azure-native rebuild** of the GCP system at `../drone-audio-sensor`
> (reference only — do not copy from it; design the smart Azure shape per piece).

A fleet of Android phones continuously capture audio, detect drones with a
two-stage ML cascade, and disseminate confirmed detections to TAK as
Cursor-on-Target. Everything here is the cloud + device rebuild for **Azure
Government**.

## Environment (Azure Government)

- Cloud: `AzureUSGovernment` · CLI: `az cloud set --name AzureUSGovernment`
- Subscription: **MCHMR** `90801063-ff19-42e4-ac07-e840b1368264`
- Tenant: `85df99c2-1b7c-4beb-91f4-e883087a4a07` · Region: **usgovvirginia**
- Resource group: **BattleLabAFTAC** (access is **RG-scoped** — can't create RGs
  or do subscription-level role assignments; deploy into this existing RG).
- Terraform: `azurerm` v4, `environment = "usgovernment"`. Set
  `ARM_ENVIRONMENT=usgovernment` + `ARM_SUBSCRIPTION_ID=<MCHMR>`.

## Pipeline (end to end)

```
 phones / simulator
   │  16 kHz audio, 5-second FLAC bursts
   ├── management ──▶ Azure IoT Hub (identity/DPS, SoH telemetry 60s, C2D commands, twin config + OTA)
   │
   └── data: HTTPS POST ──▶ ingest ──XADD──▶ Redis: audio_bursts (16k, memory-only)
                                                │
        ┌───────────────────────────────────────┼───────────────────────────────┐
        │ group "resampler"                      │ group "archiver"              │ group "detector"
        ▼                                        ▼                               ▼
   audio_bursts_8k (8k)                  Azure Blob (hourly FLAC,         detector = Angels Envy (clean YAMNet head)
   (kept 16k for future)                 sim/ + prod/ tiered lifecycle)   AE gate fires ──▶ Redis: detection_candidates
                                                                                │ group "validator"
                                                                                ▼
                                                              validator = Ganon v4 (spectrogram template-match, CPU-heavy)
                                                              confirm ──┬──▶ Redis: detections ──▶ tak_publisher ──CoT──▶ sink (drop|file|tak)
                                                                        └──▶ Cosmos DB (TTL 1h)  ──▶ admin dashboard
```

The **simulator writes directly to `audio_bursts`** (trusted context); **real
phones go through the HTTPS `ingest`** which `XADD`s the identical schema, so
every consumer treats sim and real bursts the same.

## Components (each is its own dir + service)

| Dir | Role | In → Out | Lang | Status |
|---|---|---|---|---|
| `simulator/` | fleet of fake phones (IoT Hub mgmt + Redis data) | — → `audio_bursts` | Python | ✅ proven |
| `phone/` | Android app: IoT Hub mgmt + twin/OTA, HTTPS audio | — → ingest + IoT Hub | Kotlin | ⚠️ not compiled |
| `ingest/` | HTTPS burst receiver, bearer auth | HTTPS → `audio_bursts` | Python/FastAPI | ✅ proven |
| `resampler/` | antialias 16k→8k (soxr) | `audio_bursts` → `audio_bursts_8k` | Python | ✅ proven |
| `archiver/` | hourly FLAC blobs + manifest, sim/prod prefix | `audio_bursts` → Blob | Python | ✅ proven (Azurite) |
| `detector/` | **Angels Envy** primary (clean YAMNet head) + gate | `audio_bursts` → `detection_candidates` | Python | ✅ proven (mock AE) |
| `validator/` | **Ganon v4** validation; also writes Cosmos | `detection_candidates` → `detections` + Cosmos | Python | ✅ proven (mock Ganon) |
| `tak_publisher/` | detections → CoT XML → sink | `detections` → drop/file/tak | Python | ✅ proven |
| `admin/` | operator dashboard (status + registered) | Cosmos/Redis + IoT Hub | Python/FastAPI | ✅ proven (local) |
| `infra/terraform/` | all Azure IaC (one RG/state) | — | Terraform | ✅ validates |
| `.github/workflows/` | CI: build/push images to ACR + py compile | — | Actions | ✅ |

## Two planes (the core design split)

- **Management plane → Azure IoT Hub.** Device identity (DPS, symmetric key),
  SoH telemetry (60 s), C2D commands (wipe/set_state/reboot), device twin
  (desired = config + OTA descriptor; reported = version/state). **Never carries
  audio.** Why not audio: 256 KB cap + 4 KB metering make it the wrong/expensive
  pipe for ~100 KB/5 s bursts.
- **Data plane → Redis Streams (memory-only).** `audio_bursts` is the hot path.
  TLS-only Azure Cache for Redis, **no persistence (no AOF/RDB)** — audio never
  lands on disk by design. Streams are length-trimmed (`MAXLEN`).

## Redis stream schemas (the contracts)

`audio_bursts` (one entry = one 5 s burst; written by ingest + simulator):
`device_id, session_id, seq, sample_rate, codec, duration_ms, captured_ms,
lat, lon, site, origin, audio` — **`audio` is raw FLAC bytes** (no base64, no
JSON envelope; clients use `decode_responses=False`).

`audio_bursts_8k`: same + `source_rate`. `detection_candidates`: burst fields +
`ae_drone_score/ae_peak/ae_seconds_over/ae_over_count` + `audio`.
`detections` (lightweight, no audio): `detection_id, device_id, captured_ms,
site, lat, lon, model_name, model_version, ae_*, validator, ganon_correlation,
confirmed, confirmed_ms`.

## Key decisions (the "why")

- **Two-stage cascade.** AE (cheap/fast, YAMNet head) proposes candidates;
  Ganon v4 (different modality — spectrogram template-match) validates on native
  audio. Independent modality = real second opinion, not a correlated re-vote.
  Proven: drones confirm (~0.84 corr), forced AE noise false-positives get
  vetoed (~0.008 corr → 0 detections).
- **Ganon is decoupled** because it's CPU-heavy/slow: separate service, bounded
  per-replica concurrency, KEDA-scales out on `detection_candidates` backlog —
  AE throughput is never coupled to Ganon latency.
- **AE rate:** 16 kHz preferred (YAMNet native); falls back to `audio_bursts_8k`
  and upsamples to 16k. Use the **clean** head (`model_version=clean`), not the
  hardneg one.
- **Storage:** audio is memory-only by default. The `archiver` optionally keeps
  hourly FLAC in Blob with a tiered lifecycle — `sim/` → Cold then **delete at
  ~48h** (cost proof, no spend); `prod/` → Hot→Cool(1d)→Archive(30d). Hourly
  batching (not per-burst blobs) keeps transaction cost negligible.
- **Detections store:** mirrored to **Cosmos DB serverless with native,
  per-origin TTL** — Firestore parity, for the admin's recent-detections view.
  **Real-device detections kept 30 days; simulator (`origin=sim`) detections
  expire fast (1h)** so test runs don't accumulate. The validator sets a per-doc
  TTL by origin; the container default is the 30-day prod value. Best-effort
  write; never blocks the alert.
- **TAK sink:** defaults to **`drop`** (builds + logs CoT, no network) until a
  TAK endpoint exists. `file` and mutual-TLS `tak` sinks are built and ready.
- **Identity:** managed identities everywhere (passwordless). One user-assigned
  identity (`drone-audio-ingest-id`) holds AcrPull + Cosmos Data Contributor and
  is reused by all Container Apps.

## Conventions

- **Model names:** every model gets a cool name. Primary detector head =
  **Angels Envy (AE)**. Validator = **Ganon** (argos-ganon, `../argos-ganon`).
- **`origin` tag** on every burst + IoT Hub device twin: `sim` vs `device`.
  Simulator data is tagged `sim` end-to-end (twin tag, stream field, `sim/` blob
  prefix, short Cosmos TTL) for the cheap self-deleting lifecycle.
- **Simulator audio sources** (precedence): `data/sim_clips/` sample-clip replay
  > `real_clip_dir` > synthetic. **Sample-clip replay** is the realistic default:
  each device randomly picks one long `.wav` (the 1-hour 8 kHz Shaw replay clips
  — real ambient + 2 real drones + 6 AE false positives at known slots) and
  streams it as **sequential 5 s clips, looping**, resampled to 16 kHz; read on
  demand (never loads the full hour). Ground truth logs `<file>@<offset>s`; the
  per-file `*.ground_truth.json` has the real event slots. WAVs are gitignored
  (large); place them in `data/sim_clips/`.
- **Mock-by-default models.** detector/validator run with mock AE/Ganon (no
  TensorFlow/Ganon runtime) so the cascade is testable locally; set
  `PRIMARY_MODE=real` / `GANON_MODE=real`+`GANON_CMD` with real artifacts.
- Python services: `src/<pkg>/` layout, env config prefixed per service
  (`SIM_`, `INGEST_`, `DETECTOR_`, `VALIDATOR_`, `TAKPUB_`, `ADMIN_`,
  `ARCHIVER_`, `RESAMPLER_`). Run with `PYTHONPATH=src python -m <pkg>.main`.

## Local dev (whole cascade)

Each Python service has its own `.venv`, `docker-compose.yml` (Redis), and
README. End-to-end loop, all on one Redis:

```
simulator → audio_bursts → detector → detection_candidates → validator → detections → tak_publisher (drop) / admin
                         → resampler → audio_bursts_8k
                         → archiver → Azurite blob
```

Run the simulator (`dronesim.main`), then each consumer with
`--redis-url redis://localhost:6379/0`. The admin reads the `detections` stream
(`ADMIN_DETECTIONS_SOURCE=redis`) and derives devices from it.

## Deploy

`infra/terraform/` provisions (into BattleLabAFTAC): Redis, ACR, Log Analytics,
managed identity, Cosmos (serverless + TTL), a Container Apps environment, and
all apps — `ingest` (HTTPS), `detector`/`validator`/`tak_publisher` (internal,
KEDA redis-streams scalers), `admin` (scale-to-zero HTTPS). Two-phase:

```bash
export ARM_ENVIRONMENT=usgovernment ARM_SUBSCRIPTION_ID=90801063-ff19-42e4-ac07-e840b1368264
cd infra/terraform && terraform init && terraform apply     # placeholder images
ACR=$(terraform output -raw acr_login_server)
for s in ingest detector validator tak_publisher admin; do az acr build -r "${ACR%%.*}" -t $s:v1 ../../$s; done
terraform apply -var="ingest_image=$ACR/ingest:v1" ...       # roll real images
```

CI (`.github/workflows/build-images.yml`) does the `az acr build` matrix via
OIDC; see `docs/CI.md` for the one-time federated-credential setup. If
`grant_acr_pull` fails (no role-assignment rights), set it false + use ACR admin
creds.

## Status / what's NOT done (be honest)

- **Real ML artifacts not wired:** detector/validator run **mock** models. Drop
  in the Angels Envy `.keras` (from `../yamnet-drone-detector/models/`) +
  Ganon CLI/template bank for real inference.
- **Nothing is `terraform apply`'d** — needs write access in BattleLabAFTAC
  (the recurring permission wall; IoT Hub provisioning hit it too).
- **Phone app not compiled** here (no Android SDK). Expect to fix a few Azure
  IoT SDK 2.x callback signatures (isolated in `phone/.../iot/`, flagged `NOTE`).
  OTA needs a release `signingConfig` + an APK Blob container.
- **No git remote** configured — commits are local on `main`.
- **TAK** sink is `drop` (no endpoint yet). **IoT Hub** isn't in Terraform yet
  (the simulator's `provision_iothub.sh` stands one up via `az`); the admin's
  device source defaults to `local` until a hub + service conn string exist.

## Pointers

- GCP reference (read-only): `../drone-audio-sensor`
- Ganon (validator modality): `../argos-ganon`
- YAMNet / Angels Envy training + model artifacts: `../yamnet-drone-detector`
- CI setup: `docs/CI.md`
