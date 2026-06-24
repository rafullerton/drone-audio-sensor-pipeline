# Drone Audio Sensor Pipeline

A fleet of edge sensors (Android phones, SDRs, API/stream bridges) continuously
capture audio, a two-stage ML cascade detects drones, and confirmed detections
are disseminated to TAK as Cursor-on-Target. This repo is the **cloud + device
build for Azure Government**.

> **This README is the developer guide** — architecture, build/deploy, and the
> common "how do I…" tasks. For the detailed change history, live deploy status,
> and the "why" behind every decision, see **[LLM_CONTEXT.md](LLM_CONTEXT.md)** (the
> canonical source of truth) and the deep-dives in **[docs/](docs/)**.

---

## Table of contents

- [What it does](#what-it-does)
- [Architecture](#architecture)
  - [Two planes](#two-planes-the-core-split)
  - [End-to-end pipeline](#end-to-end-pipeline)
  - [Components](#components)
  - [Redis stream contracts](#redis-stream-contracts)
- [Repository layout](#repository-layout)
- [Build & deploy](#build--deploy)
- [Local development](#local-development)
- [How-to: connect a new sensor (write a feeder)](#how-to-connect-a-new-sensor-write-a-feeder)
- [How-to: add sensors (new, or from Shaw/QST)](#how-to-add-sensors-new-or-from-shawqst)
- [How-to: common changes](#how-to-common-changes)
- [Auth & security](#auth--security)
- [Further reading](#further-reading)

---

## What it does

```
edge sensors  ──5 s FLAC bursts──▶  cloud cascade  ──confirmed detections──▶  TAK (CoT) + operator dashboard
(phones, bridges)                   (voice gate · detector · validator)
```

Every sensor does exactly one thing on the data plane: **POST 5-second FLAC
audio bursts to an HTTPS `ingest` endpoint**. From there the burst flows through
a shared cascade — a Silero voice/PII gate, the **Angels Envy** YAMNet detector,
and the **GANON v6p "Phantom"** validator — and confirmed drone detections are
published as Cursor-on-Target and mirrored to Cosmos DB for the dashboard.

Adding a new audio source means writing **only** the `source → bursts` adapter;
the entire cascade is reused.

---

## Architecture

### Two planes (the core split)

The system deliberately separates **management** from **data**:

| Plane | Transport | Carries | Why |
|---|---|---|---|
| **Management** | **Device-signed HTTPS on `ingest` (Barrel Proof)** | enrollment + key rotation (`/v1/enrollment/*`), SoH telemetry (`/v1/soh` → `sensors:soh`), config/OTA/commands (Azure-signed `/v1/device-config`: capture on/off, OTA descriptor, remote wipe/reboot) | Rides the existing ingest app + Cosmos registry — no extra service. **Never carries audio** — config payloads only; bursts go on the data plane. |
| **Data** | **Redis Streams** (Azure Cache for Redis, TLS, **memory-only — no AOF/RDB**) | the `audio_bursts` hot path + downstream streams | Audio never lands on disk by design. Streams are length-trimmed ring buffers (`MAXLEN`). |

### End-to-end pipeline

```
 phones / simulator / bridges (shaw, webcam)
   │  16 kHz audio, 5-second FLAC bursts
   ├── management ──▶ device-signed HTTPS on ingest (no IoT Hub):
   │                    /v1/enrollment/* (identity + key rotation),
   │                    /v1/soh (SoH → sensors:soh),
   │                    /v1/device-config (Azure-signed: config + OTA + commands)
   │
   └── data: HTTPS POST ──▶ ingest ──XADD──▶ Redis: audio_bursts (memory-only)
                                              │  FOUR parallel consumer groups read audio_bursts:
        ┌──────────────────┬─────────────────┼───────────────────┬─────────────────────────────┐
        │ grp "detector"   │ grp "resampler" │ grp "archiver"    │ grp "ast" = voice gate (SIDECAR)
        ▼                  ▼                 ▼                   ▼  (parallel, NOT in series ahead
   Angels Envy         audio_bursts_8k   Azure Blob (hourly      of the detector)
   Triple Oak          (8 kHz, for Kilo) FLAC, sim/+prod/ tiered) Silero VAD → writes verdict
   (YAMNet, 16 kHz,                      joins voice verdict at   voice:<msg_id> (TTL). Read only
    −50 dBFS floor)                      flush; strips voice-only by the archiver, at archive time.
        │ gate fires                     bursts (PII)
        ▼
   Redis: detection_candidates
        │ grp "validator"
        ▼
   GANON v6p "Phantom"  (spectrogram template match + RandomForest TP/FP gate)
   confirm ──┬──▶ Redis: detections ──▶ tak_publisher ──CoT/TCP──▶ TAK endpoint
             └──▶ Cosmos DB (per-origin TTL: sim 1 h / prod 1 y) ──▶ admin dashboard
```

**Why the cascade ordering:** Stage 1 (**Angels Envy**, ~27 ms/burst) is a cheap,
high-recall YAMNet gate run on *every* burst; it fires a candidate. Stage 2
(**GANON v6p**) is a genuinely independent modality (spectrogram template match +
RandomForest gate, *not* a correlated CNN-on-CNN re-vote) run only on candidates.
The **−50 dBFS RMS loudness floor** ("Triple Oak") skips near-silent bursts before
scoring so neither model hallucinates a drone in a quiet-room noise floor.

**Why the voice gate is a sidecar, not in-line:** the voice/PII verdict is only
consumed by the *archiver* at archive time. Putting Silero's ~17 ms scoring
*ahead* of the detector would add latency to the detection hot path for a result
nothing reads for hours. So the gate is one of four **parallel** consumers of
`audio_bursts`; the detector sees a burst the instant a producer XADDs it. PII is
enforced at archive: the archiver joins the `voice:<msg_id>` verdict by stream id
and strips a voice-tagged burst from the persistent blob **unless** a confirmed
detection lands within ±60 s on that device.

### Components

Each component is its own directory and its own Container App. Python services use
a `src/<pkg>/` layout and a per-service env prefix.

| Dir | Role | In → Out |
|---|---|---|
| `ingest/` | HTTPS burst receiver; per-device bearer auth + **Barrel Proof signature verify (shadow)** + device registry/enrollment | HTTPS → `audio_bursts` |
| `ast_filter/` (app **`drone-audio-voice-filter`**) | **voice/PII sidecar**: Silero VAD scores voice, writes `voice:<msg_id>` verdict for the archiver; XACKs a burst only once its verdict is durably written (ack-after-verdict) | `audio_bursts` → `voice:<msg_id>` |
| `detector/` | **Angels Envy Triple Oak** — YAMNet head, 16 kHz, −50 dBFS floor + seconds-over gate | `audio_bursts` → `detection_candidates` |
| `resampler/` | antialias 16 k→8 k (soxr) for the Kilo path / Live tap | `audio_bursts` → `audio_bursts_8k` |
| `validator/` | **GANON v6p "Phantom"** — template match + RF TP/FP gate; confirms candidates | `detection_candidates` → `detections` + Cosmos |
| `archiver/` | hourly FLAC blobs + manifest; voice-strip at flush; tiered lifecycle | `audio_bursts` (+ verdict) → Blob + Cosmos `audio_catalog` |
| `tak_publisher/` | detections → CoT XML → sink (`drop` / `file` / `tak`) | `detections` → TAK |
| `tak_receiver/` | **test-only** CoT receiver (TCP 8087 → Redis `cot_received`, shown in admin TAK tab) | TCP → Redis |
| `admin/` | operator dashboard (Status, Detections, Availability, Sensors, Registered, **Pending Phones**, Replay, TAK, Users); Registered reads the signing registry (`ADMIN_DEVICES_SOURCE=registry`), Sensors shows signed SoH + key-validation stoplight; auth + site-RBAC | Cosmos + Redis + Blob |
| `phone/` (**Bonded**) | Android app: signs each burst/SoH (**Barrel Proof** ES256 JWS), HTTPS audio + signed mgmt (SoH/config/OTA via the signed paths); **IoT-free** (`IotHubManager` gated off). Self-enrolls → admin approves in **Pending Phones** → adopts a codeword device id `<CODEWORD>-NNN` (no site embedded). Prebuilt USB kit in `phone/kit/` (`provision.sh`, `--wipe` to reload) (Kotlin) | → ingest |
| `gov_receiver/` (app **`drone-audio-gov-receiver`**) | **temporary** dual-path A/B latency harness for a government `zip{json,wav}` feed (SAS/blob path vs direct/Redis path — one archived, one not). Teardown reminder in `gov_receiver.tf` | gov zip → Blob / Redis |
| `gateway/` | reference relay (GCP/AWS): forwards `X-Device-JWS` opaquely; not in this repo's TF | phones → ingest |
| `shaw_bridge/` | QST live-pull → ingest (pull-API feeder; device ids `ARGOS-SH###`, site Shaw) | QST → ingest |
| `webcam_bridge/` | public-webcam live audio → ingest (a stream feeder) | YouTube → ingest |
| `simulator/` | **test-only** fake-phone fleet — **BLANTONS** @ Buffalo Trace (never archived) | → `audio_bursts` |
| `tier_sync/` | reconcile `audio_catalog.tier` vs real blob tiers (built, not deployed) | Blob → Cosmos |
| `infra/terraform/` | all Azure IaC (one RG, one state) | — |

**Test-only components** (`simulator`, `webcam_bridge`, `tak_receiver`, mock model
modes, the bootstrap admin) are tagged `tier = "test"` and count-gated on
`*_enabled` flags. See **[docs/TEST_COMPONENTS.md](docs/TEST_COMPONENTS.md)** for
the production deploy checklist.

### Device signing (Barrel Proof)

Phones (**Bonded**) sign every burst/SoH with a P-256 key held in Android
Keystore and attach it as a compact **ES256 JWS** in `X-Device-JWS`; the signed
manifest binds the exact audio via `audio_sha256`. Azure (`ingest`) verifies
before trusting any metadata: resolve the device fingerprint (**Proofmark**,
`kid`) against a two-model Cosmos registry, check the ES256 signature + device
binding + audio hash, then stamp `signature_verified`. Relays (GCP/AWS `gateway/`)
forward the JWS opaquely — they can't mint identity. Enrollment is **Rickhouse**
(`/v1/enrollment/*`).

Currently **shadow** (verify + stamp, never drop); the admin Sensors page shows a
per-device stoplight (🟢 verified / 🔴 failed / 🟡 unsigned). Full design:
[docs/DEVICE_SIGNING_ARCHITECTURE_PLAN.local.md](docs/DEVICE_SIGNING_ARCHITECTURE_PLAN.local.md).

### Redis stream contracts

Clients use `decode_responses=False` — **`audio` is raw FLAC bytes** (no base64, no
JSON envelope).

- **`audio_bursts`** (one entry = one 5 s burst): `device_id, session_id, seq,
  sample_rate, codec, duration_ms, captured_ms, received_ms, lat, lon, site,
  origin, audio`. `received_ms` is the ingest (server) clock; `captured_ms` is the
  device clock.
- **`audio_bursts_8k`**: same + `source_rate`.
- **`detection_candidates`**: burst fields + `ae_drone_score/ae_peak/
  ae_seconds_over/ae_over_count` + `audio`.
- **`detections`** (lightweight, no audio): `detection_id, device_id, captured_ms,
  received_ms, site, lat, lon, model_name, model_version, ae_*, validator,
  ganon_correlation, confirmed, confirmed_ms`.
- **`voice:<msg_id>`** (side-channel key, TTL'd): the voice gate's per-burst
  verdict `<0|1>:<score>`, keyed by the `audio_bursts` entry id.

> **Producers write to `audio_bursts`.** `ingest`, `simulator`, and every feeder
> XADD directly to `audio_bursts` (`INGEST_REDIS_STREAM` / `SIM_REDIS_STREAM` /
> etc. = `audio_bursts`); the voice gate, detector, resampler, and archiver are all
> parallel consumer groups on it. `audio_bursts` is trimmed by the **producers'**
> `*_REDIS_MAXLEN` (the lowest wins the trim, so keep them equal, e.g. 2000). If a
> producer comes up but its `sensors:audio` heartbeat never appears, check its
> `*_REDIS_STREAM` is `audio_bursts`.

---

## Repository layout

```
ingest/ ast_filter/ detector/ resampler/ validator/ archiver/   # the cascade (Python, src/<pkg>/)
tak_publisher/ tak_receiver/ admin/                             # output + ops
phone/                                                          # Android app (Kotlin); phone/kit/ = prebuilt APK + provision.sh
shaw_bridge/ webcam_bridge/ simulator/                          # feeders + stress rig
gateway/                                                        # phone→ingest middle-man relay (deploy anywhere; not in this repo's TF/CI)
infra/terraform/                                                # all Azure IaC
scripts/                                                        # ops helpers (stage_components, redis_stream_check, …)
docs/                                                           # AUTH, CI, COST_MODEL, TEST_COMPONENTS, STRESS_TEST_1K
LLM_CONTEXT.md                                                  # canonical history + live status
```

**De-vendored model components.** The proprietary/reusable model code lives in
separate private repos and is **pulled onto disk at build time**, not vendored
here (this repo is the model-agnostic *pipeline*):

- `jwehlen-cell/ganon-v4` — the GANON template matcher (validator + admin Replay)
- `jwehlen-cell/kilo-lani` — the Kilo Lani model + inference (alternate detector/validator)
- `jwehlen-cell/qst-client` — the QST Keycloak/audio client (`shaw_bridge`)

A fresh clone must run **`scripts/stage_components.sh`** to pull these before
building. The de-vendored paths are gitignored (see `.gitignore`); the pipeline
still imports/runs in **mock** mode without them.

---

## Build & deploy

### Environment (Azure Government)

```bash
az cloud set --name AzureUSGovernment
export ARM_ENVIRONMENT=usgovernment
export ARM_SUBSCRIPTION_ID=90801063-ff19-42e4-ac07-e840b1368264   # MCHMR
# Resource group: BattleLabAFTAC   Region: usgovvirginia (data) / usgovtexas (compute)
# ACR: droneaudioacrmchmr           Container Apps env: drone-audio-env
```

Access is **RG-scoped** (BattleLabAFTAC) — you cannot create resource groups or do
subscription-level role assignments. Terraform is pinned `azurerm 4.60.0`,
`environment = "usgovernment"`, `resource_provider_registrations = "none"`.

### Provision (Terraform)

```bash
cd infra/terraform && terraform init
terraform apply -var-file=mchmr.auto.tfvars          # provisions Redis, ACR, Cosmos (incl. device-signing registry: device_keys/device_slots), Container Apps env + apps (placeholder images)
```

### Build & roll images

App container images are **`lifecycle.ignore_changes`d** in Terraform, so you push
new images **out of band** — `terraform apply` never rolls an image.

```bash
ACR=droneaudioacrmchmr
# Build (CI does this via OIDC; see docs/CI.md)
az acr build -r $ACR -t detector:v2 ./detector
# Roll (out of band — TF won't push image changes)
az containerapp update -g BattleLabAFTAC -n drone-audio-detector --image $ACR.azurecr.us/detector:v2
```

### Deploy discipline (read before any `terraform apply`)

- **Never run a blanket `terraform apply`.** Use **targeted** applies:
  `terraform apply -target=azurerm_container_app.<x> -var=...`.
- A **targeted apply reverts out-of-band env on that resource** — diff live env
  (`az containerapp show … env`) against the `.tf` first, and keep TF variable
  defaults equal to production truth.
- A full plan needs apply-time vars (`qst_*` creds, `webcam_bridge_enabled=…`,
  image vars) or it shows false **destroys**.
- **ACR pull** uses an **admin-cred registry fallback** (`grant_acr_pull=false` —
  no role-assignment rights); a managed-identity registry hangs provisioning.

CI: `.github/workflows/build-images.yml` runs the `az acr build` matrix via OIDC —
see **[docs/CI.md](docs/CI.md)**.

---

## Local development

Each Python service has its own `.venv`, a `docker-compose.yml` for Redis, and a
README. Run the whole cascade against one local Redis, in **mock** model mode (no
TensorFlow/GANON needed):

```bash
# one Redis for everything
docker compose -f simulator/docker-compose.yml up -d

# run each service: PYTHONPATH=src python -m <pkg>.main --redis-url redis://localhost:6379/0
PYTHONPATH=src python -m dronesim.main      --redis-url redis://localhost:6379/0   # simulator → audio_bursts
PYTHONPATH=src python -m detector.main      --redis-url redis://localhost:6379/0   # → detection_candidates
PYTHONPATH=src python -m validator.main     --redis-url redis://localhost:6379/0   # → detections
PYTHONPATH=src python -m resampler.main     --redis-url redis://localhost:6379/0
PYTHONPATH=src python -m archiver.main      --redis-url redis://localhost:6379/0   # → Azurite blob
```

Models default to **mock** so the cascade is testable locally; set `*_MODE=real` /
`*_BACKEND=…` with real artifacts to run the real models. The admin reads the
`detections` stream (`ADMIN_DETECTIONS_SOURCE=redis`).

> **The simulator is NOT a feeder — it bypasses `ingest`.** `dronesim` `XADD`s
> bursts **straight to Redis `audio_bursts`** (`simulator/.../dataplane.py`), so it
> carries **no ingest bearer token and no OTA SAS** — there's no data-plane auth to
> satisfy (it's behind the trusted Redis) and no OTA (it's a Container App, rolled
> by image, not a managed device). Because it skips `ingest`, it **stamps its own
> `site`/`origin`/`received_ms`** rather than getting them server-side from
> `INGEST_DEVICE_MAP` (`origin=sim`). Don't give the simulator a token or expect it
> in the allowlist — that's the deliberate test-rig vs. production-sensor split.

---

## How-to: connect a new sensor (write a feeder)

Any source — SDR, pull API, public stream, file replay — becomes a sensor by
producing FLAC bursts and POSTing them to `ingest`. **Copy a reference feeder:**
`shaw_bridge/` (pull-API pattern) or `webcam_bridge/` (live-stream pattern).

**1. Produce bursts.** Decode your source to **mono PCM**, chop into **5 s**
chunks, encode each as **FLAC** (`soundfile`, `PCM_16`). 16 kHz is ideal (native
to the Angels Envy path); any rate works if you set `x-sample-rate` honestly, but
resample to 16 k in the feeder if you can.

**2. POST each burst** to `https://<ingest-fqdn>/v1/bursts`:

```
POST /v1/bursts
Content-Type: application/octet-stream
Authorization: Bearer <token>          # REQUIRED — per-device auth is enforced (see below)
x-device-id:   <your-sensor-id>
x-seq:         <monotonic int>
x-captured-ms: <epoch ms, device clock>
x-sample-rate: 16000
x-duration-ms: 5000
x-codec:       flac
x-origin:      <fleet tag>     # OPTIONAL — see note; server can assign it
x-site:        <site label>    # OPTIONAL — site is server-side info; server can assign it
x-lat: <lat>   x-lon: <lon>
x-session-id:  <optional>

<raw FLAC bytes>
```

Reuse `webcam_bridge/.../ingest_client.py` verbatim — it sends the bearer when
`INGEST_TOKEN` is set. Responses: **2xx** = XADDed; **401** = bad/missing token;
**403** = token valid but not for that `x-device-id`.

**3. Pick an `origin` tag.** `device` (phones), `sim` (throwaway — ~1 h Cosmos
TTL), `argos` (Shaw), `webcam`. Non-`sim` origins get the prod (1-year) TTL.

> **Site + origin are SERVER info for hardened sensors.** `ingest` can stamp
> `site`/`origin` itself, keyed by `x-device-id`, via the **`INGEST_DEVICE_MAP`**
> env (`{device_id: {site, origin}}`). A device **in the map is authoritative** —
> the client's `x-site`/`x-origin` are ignored (so a captured/spoofing sensor can't
> claim another site/mission, and the device id can be an opaque **site codeword**
> like `GRANITE-003` that reveals nothing). A device **not in the map** falls back
> to the headers above (the simple feeder path). Phones omit both headers and are
> mapped server-side; new fleets should do the same. See *Credentials & expiry*.

**4. Run the feeder wherever it lives — `ingest` is a public HTTPS endpoint.**
A feeder needs only network reach to `https://<ingest-fqdn>/v1/bursts` and a
valid token; it does **not** have to run in Azure. For a **phone fleet** the
expected pattern is a **middle-man gateway in a separate cloud VPC** (AWS / GCP /
on-prem — need not be Azure): the phones report to that gateway, and the gateway
relays each burst to `ingest` under the phone's `x-device-id` plus a single
**gateway token** (a `PREFIX-*` owner covering all its device ids — see token
section below). Adding phones is purely "stand up / point a gateway at the ingest
URL" — **no Azure Container App, no Terraform here.**

> **Ready-to-deploy reference: [`gateway/`](gateway/).** A lean, fast (async
> accept + warm keep-alive pool to ingest) relay that speaks the same
> `/v1/bursts` contract — so pointing a phone at it is a config change (pushed via
> the signed `/v1/device-config`), not a rebuild. The pipeline token lives **only** in the gateway; phones hold their own
> revocable inbound tokens. Runs on a 0.25–0.5 vCPU / 256–512 MB container (or the
> smallest burstable VM) — see [`gateway/README.md`](gateway/README.md) for config,
> sizing, and latency notes.

> ⚠️ **The local Azure Container App feeder is the exception, not the rule.** The
> only feeder that runs as a Container App in *this* deployment is the
> **`shaw_bridge`**, and it is **temporary** — it lives next to the pipeline only
> because it must pull from the upstream QST API. **Do not copy it for a phone
> fleet.** Put the gateway in whatever cloud the phones already talk to. (The
> Container-App recipe, if you ever truly need a co-located bridge, is under
> "Adding Shaw (QST) sensors" below.)

**Gotchas** (from `webcam_bridge`): make source reads **non-blocking** with a
stall-timeout + reconnect; **capture child-process stderr** (ffmpeg/yt-dlp
failures are otherwise invisible); log a periodic burst **heartbeat**; verify the
source actually carries audio. Confirm flow end-to-end via the admin
`sensors:audio` heartbeat (Sensors tab).

---

## How-to: add sensors (new, or from Shaw/QST)

Two delivery models — pick by sensor type:

- **Phones / new fleets → a middle-man gateway (any cloud).** Phones POST to a
  relay/gateway running in **their own VPC** (AWS / GCP / on-prem — *not* Azure),
  which forwards bursts to the public `ingest` endpoint under a `PREFIX-*`
  gateway token. This is the normal path; it needs **no Azure deployment** —
  just an ingest token. (A phone instead enrolls itself via the signed
  `/v1/enrollment/*` flow; no gateway token.) See the feeder how-to above.
- **Shaw / QST → the temporary `shaw_bridge` Container App.** The *only* feeder
  hosted in this Azure deployment, because it must pull from the upstream QST
  API. Treat it as a **stopgap**, Shaw-specific — see "Adding Shaw (QST) sensors"
  below.

Onboarding depends on the origin: **a feeder** (token-bearer) needs only an
entry in the ingest token allowlist (`INGEST_AUTH_TOKENS`) — feeders are exempt
from signature enforcement and don't enroll. **A phone** carries no token: it
**enrolls via the signed `/v1/enrollment/*` flow** (which mints its ES256 key in
the registry), then signs every burst/SoH; config/OTA/commands reach it via the
signed `/v1/device-config`. **No IoT Hub registration** anywhere.

### Issue an ingest token (data-plane auth)

`ingest` enforces **per-device bearer tokens** via `INGEST_AUTH_TOKENS`, a JSON
`{token: owner}` map (stored as a secret). The token's `owner` is matched against
the burst's `x-device-id`:

- exact id (e.g. `PHONE-PATRICK-003`) → a **per-device** token (a leaked phone
  token can't impersonate another device),
- trailing-`*` **prefix** (e.g. `ARGOS-SHAW-*`) → a **gateway** token for a
  fan-out feeder that POSTs under many ids,
- bare `*` → any device.

```bash
T=$(openssl rand -hex 32)
# add the token→owner entry to ingest's map (merge with the existing map, then):
az containerapp secret set -g BattleLabAFTAC -n drone-audio-ingest --secrets ingest-auth-tokens='{"<T>":"<DEVICE-OR-PREFIX-*>", …}'
az containerapp update    -g BattleLabAFTAC -n drone-audio-ingest --set-env-vars INGEST_AUTH_TOKENS=secretref:ingest-auth-tokens
# give the token to the feeder:
#  - middle-man gateway (other VPC): hold ONE PREFIX-* token as a secret in the
#    gateway; it sends the bearer on every relayed burst (it never re-issues
#    per-device — the prefix owner covers the whole fleet)
#  - shaw_bridge: set SHAW_INGEST_TOKEN / INGEST_TOKEN env (as a secret) and restart
# (Phones don't use ingest tokens — they sign with their enrolled ES256 key, and
#  receive config via the signed /v1/device-config, not a token push.)
```

**Order matters:** push the token to the feeder *first*, then add it to ingest's
map — otherwise the feeder 401s until it has the token.

### Management plane: enrollment (phones) vs. allowlist (feeders)

There is **no IoT Hub registration**. The management plane is the device-signed
HTTPS endpoints on `ingest`, and enforcement is **per-origin**:

- **Phones** (`GRANITE-*` prefix) **must sign**. A phone enrolls itself through
  the signed `/v1/enrollment/{challenge,register,status,rotate}` flow — its ES256
  key lands in the Cosmos signing registry (`device_keys`/`device_slots`). Knox
  batch OTP auto-accepts; otherwise an admin approves it on the **Pending Phones**
  page. It then receives config/OTA/commands via the signed `/v1/device-config`.
- **Token feeders** (Shaw `ARGOS-SH*`, webcam, `GOV-*`) use bearer tokens and are
  **exempt from signing** — adding one is just the `INGEST_AUTH_TOKENS` allowlist
  entry above. They don't enroll and aren't in the signing registry.

### Credentials & expiry — what lasts, what doesn't

Credentials per sensor (a phone signs; a token feeder bears a token). **Only the
OTA SAS expires** — internalize that before onboarding a new site or gateway:

| Credential | Grants | Expires? | Revoke / rotate |
|---|---|---|---|
| **Device signing key** (ES256, Android Keystore; registered in Cosmos `device_keys`) | both planes for a phone — signs bursts (data) **and** SoH/config (mgmt). The **durable recovery anchor** | **No** | set `device_keys` status=`revoked` in the registry; re-enroll via OTP regenerates the key |
| **Ingest bearer token** (token feeders) | data plane (POST audio) | **No** (static) | `sensor_cred.py revoke` / `rotate` (data-plane only, recoverable) |
| **OTA SAS** (in the signed `/v1/device-config` OTA descriptor) | download the APK blob | **Yes — 7 days** | `revoke-ota <device>` (deletes its blob) |

- The signing key is **per-device**; a compromised phone is killed by flipping
  its `device_keys` registry entry to `revoked`, and re-enrolling via OTP
  regenerates a fresh key — the durable recovery anchor is the registry, not any
  hub identity. Runbook in
  [docs/SENSOR_SECURITY_RUNBOOK.md](docs/SENSOR_SECURITY_RUNBOOK.md).
- The ingest token never lapses, so a token feeder **never loses the data plane to
  expiry** — only to an explicit revoke. Rotation is recovery-safe.

**OTA + the expiring SAS** (`scripts/ota_push.py`):

```bash
scripts/ota_push.py --apply lock-apks                         # apks container private (SAS-only access)
scripts/ota_push.py --apply push app.apk 21 "Gen 3.21" GRANITE-003 GRANITE-004   # per-device blob + own 7-day SAS each
scripts/ota_push.py --apply revoke-ota GRANITE-004            # kill ONE device's OTA (delete its blob)
```

Each device gets its **own blob** (`apks/<device>/app-X.apk`) + **own SAS** — no
shared OTA credential, individually revocable. **A device dark past the 7-day SAS
keeps running fine; it just can't OTA** until the SAS is re-minted.
**`scripts/twin_refresh.py`** re-mints each device's OTA SAS in the signed
`/v1/device-config` descriptor before it lapses — run it on a schedule so a
months-dark sensor wakes to a valid OTA descriptor:

```bash
scripts/twin_refresh.py --apply --interval 21600              # every 6 h; dry-run without --apply
```

### Adding Shaw (QST) sensors specifically

> **Temporary, Shaw-only.** This is the one feeder hosted inside the Azure
> deployment — it has to be co-located to pull the upstream QST API. It is a
> stopgap until Shaw audio arrives over the same gateway→`ingest` path as phones.
> For any *new* (non-Shaw) sensor, use the middle-man gateway model above instead
> of standing up another Container App.

Shaw stations (`ARGOS-SHAW-SH###`) are fed by the **`shaw_bridge`** Container App,
which live-pulls audio windows from the upstream QST API (`/api/v1/audio`, clean
WAV) using Keycloak client-credentials, chops them into 5 s FLAC bursts, and POSTs
to ingest under `origin=argos`. To add/refresh Shaw stations:

1. Ensure the Shaw bridge's gateway token owner (`ARGOS-SHAW-*`) is in ingest's
   map (token feeders are exempt from signing — no enrollment needed).
2. The bridge auto-discovers active SH stations from QST inventory — no roster
   edit needed for stations the QST source already serves.

The bridge's Container-App shape (the recipe to copy *only* if you must
co-locate another QST-style puller): a no-ingress app **count-gated on an
`_enabled` bool**, `min=max=1` (one process drives the roster — never scale out),
the shared user identity + ACR admin-cred fallback, and
`lifecycle.ignore_changes` on the image. Build with `az acr build`; roll with
`az containerapp update --image`; it is **not** in the CI matrix (build
manually).

QST credentials live **outside this repo** at `../yamnet-drone-detector/.env`
(`QST_*`) and are passed at apply time (the bridge is `count`-gated on
`qst_client_secret`):

```bash
ENV=../../../yamnet-drone-detector/.env; get(){ grep "^$1=" "$ENV"|cut -d= -f2-; }
terraform apply -var-file=mchmr.auto.tfvars \
  -var="shaw_bridge_image=droneaudioacrmchmr.azurecr.us/shaw-bridge:v1" \
  -var="qst_client_id=$(get QST_CLIENT_ID)" -var="qst_client_secret=$(get QST_CLIENT_SECRET)" \
  -var="qst_kc_url=$(get QST_KC_URL)" -var="qst_realm=$(get QST_REALM)" -var="qst_api_base=$(get QST_API_BASE)"
```

---

## How-to: common changes

All runtime settings are **env vars with a per-service prefix** (`INGEST_`,
`DETECTOR_`, `VALIDATOR_`, `ARCHIVER_`, `RESAMPLER_`, `TAKPUB_`, `ADMIN_`, `AST_`,
`SIM_`, `SHAW_`, `WEBCAM_`). Change one live:

```bash
az containerapp update -g BattleLabAFTAC -n drone-audio-<app> --set-env-vars KEY=VALUE
```

> Remember: a later **targeted** `terraform apply` on that app will **revert**
> out-of-band env to the `.tf` default. For anything meant to persist, also land
> it in the app's `.tf` (and keep the TF default = production truth).

### Switch the detector model

```bash
# Angels Envy (YAMNet, 16 kHz) — production default:
--set-env-vars DETECTOR_PRIMARY_MODEL=angels-envy DETECTOR_PRIMARY_MODE=real
# Kilo Lani (spectrogram CNN, reads audio_bursts_8k):
--set-env-vars DETECTOR_PRIMARY_MODEL=kilo
# No-TensorFlow stand-in (local/dev):
--set-env-vars DETECTOR_PRIMARY_MODE=mock
```

Both real models are baked into the detector image; swap by env, or build a new
image tag if the artifacts changed.

### Switch the validator model

```bash
# GANON v6p "Phantom" (independent-modality template matcher + RF gate) — production:
--set-env-vars VALIDATOR_BACKEND=ganon-v4      # (env name kept for compat; runs the v6p pkg)
# Kilo Lani as validator (a more-correlated 2nd opinion):
--set-env-vars VALIDATOR_BACKEND=kilo
# Mock (local/dev):
--set-env-vars VALIDATOR_BACKEND=mock
```

### Tune the loudness floor (Angels Envy Triple Oak)

The detector skips bursts below a pre-scoring RMS floor so it can't hallucinate a
drone in a quiet-room noise floor (real Shaw drones sit ~−28 dBFS; quiet rooms
~−67 dBFS).

```bash
--set-env-vars DETECTOR_RMS_FLOOR_DBFS=-50     # production default (model_version=triple-oak)
--set-env-vars DETECTOR_RMS_FLOOR_DBFS=-120    # effectively disable the floor
```

A frozen eval fixture for this behavior (1 h of real quiet-room audio + GANON
v4/v6/v6p outputs) lives in `data/examples/quiet_room_patrick_2026-06-12/`.

### Change the TAK sink

```bash
--set-env-vars TAKPUB_SINK=drop                # build + log CoT, no network (default-safe)
--set-env-vars TAKPUB_SINK=tak TAKPUB_TAK_HOST=<host>   # send CoT over TCP to a TAK endpoint
```

`tak_receiver` is a **test-only** internal CoT receiver; for production point
`TAKPUB_TAK_HOST` at a real TAK server.

### Scaling & MAXLEN

- Hot-path consumers (detector/validator) scale on **CPU 65%** (KEDA redis-streams
  lag triggers never fired); for constant load, provision the `min` replicas.
- **Every stream consumer name must be per-replica** (keyed on hostname) or the
  consumer group can't distribute and scaling does nothing.
- Stream `MAXLEN` is set by the **producers** (`INGEST_REDIS_MAXLEN`,
  `SIM_REDIS_MAXLEN`, `RESAMPLER_DEST_MAXLEN`, validator `DETECTIONS_MAXLEN`) — the
  lowest producer maxlen wins the trim. Keep Redis `used_memory < 70 %` and
  `evicted_keys` at 0 (`scripts/redis_stream_check.py`).

See **[docs/STRESS_TEST_1K.md](docs/STRESS_TEST_1K.md)** for the scaling findings.

---

## Auth & security

- **Ingest:** per-device bearer tokens (above). `openapi.json`/docs are disabled.
- **Credential lifecycle:** the device signing key (durable management/recovery
  **anchor**, revoke via `device_keys` status / re-enroll via OTP) and the ingest
  token (data plane, token feeders) are **static — they never expire**, only
  revoke/rotate; the **OTA SAS is the one expiring credential** (7-day, per-device,
  re-minted by `twin_refresh.py`). A site codeword can be the device id so a captured sensor
  reveals no site/mission; `site`/`origin` are stamped server-side
  (`INGEST_DEVICE_MAP`). Full model + tooling (revoke/rotate, OTA hygiene,
  anomaly quarantine, remote recovery): **[docs/SENSOR_SECURITY_RUNBOOK.md](docs/SENSOR_SECURITY_RUNBOOK.md)**.
- **Admin dashboard:** required login (`ADMIN_REQUIRE_AUTH=true`). Two paths to one
  identity — **Entra** Easy Auth (org users) and **local** username/password
  (Argon2id + signed session cookie, for SCIF operators). Authorization is a
  `users` Cosmos container (`role` admin/viewer + `allowed_sites`); default-deny,
  re-read each request. Login lockout (5/15 min, per-email **and** per-IP). Full
  runbook: **[docs/AUTH.md](docs/AUTH.md)**.
- **Site-RBAC:** every site-bearing view is filtered to the caller's
  `allowed_sites` (admins bypass). Sites (`Patrick · Shaw · R&D`) are derived at
  read time from the record's `site` (now server-assigned via `INGEST_DEVICE_MAP`)
  and the device-id codeword (`admin/site.py`, e.g. `GRANITE*` → Patrick).
- **Identity:** managed identities everywhere (passwordless); one user-assigned
  identity holds AcrPull-fallback + Cosmos Data Contributor, reused by all apps.

---

## Further reading

| Doc | What |
|---|---|
| **[LLM_CONTEXT.md](LLM_CONTEXT.md)** | Canonical source of truth — full history, live deploy status, every decision's "why" |
| [docs/AUTH.md](docs/AUTH.md) | Admin auth + site-RBAC runbook |
| [docs/CI.md](docs/CI.md) | CI / OIDC federated-credential setup |
| [docs/COST_MODEL.md](docs/COST_MODEL.md) | Cost model + fleet×time projections |
| [docs/TEST_COMPONENTS.md](docs/TEST_COMPONENTS.md) | Test-only components + production deploy checklist |
| [docs/STRESS_TEST_1K.md](docs/STRESS_TEST_1K.md) | Scaling findings at 500–1000 sensors |
```
