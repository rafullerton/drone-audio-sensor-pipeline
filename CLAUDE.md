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
- Terraform: `azurerm` **4.60.0 pinned**, `environment = "usgovernment"`,
  `resource_provider_registrations = "none"` (RG-scoped account can't register
  providers). Set `ARM_ENVIRONMENT=usgovernment` + `ARM_SUBSCRIPTION_ID=<MCHMR>`.
- **Two-region split.** Data/management/registry/Cosmos/IoT Hub/Log Analytics
  live in **usgovvirginia** (`var.location`). The **compute plane** — Container
  Apps environment + Redis — is in **usgovtexas** (`var.compute_location` in
  `mchmr.auto.tfvars`) because usgovvirginia AKS capacity repeatedly failed.
  Cross-region writes (Texas compute → Virginia Cosmos/IoT Hub) are low-volume
  and fine. **Cosmos/Log Analytics location is force-new** — keep them on
  `var.location` or an apply destroys/recreates them.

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
        ▼                                        ▼                               ▼ (reads audio_bursts_8k)
   audio_bursts_8k (8k)                  Azure Blob (hourly FLAC,         detector = Kilo Lani (spectrogram CNN, 8 kHz)
   (kept 16k for future)                 sim/ + prod/ tiered lifecycle)   gate fires ──▶ Redis: detection_candidates
                                                                                │ group "validator"
                                                                                ▼
                                                              validator = Ganon v4 (spectrogram template-match, CPU-heavy)
                                                              confirm ──┬──▶ Redis: detections ──▶ tak_publisher ──CoT──▶ sink (drop|file|tak)
                                                                        └──▶ Cosmos DB (per-origin TTL: sim 1h / prod 30d)  ──▶ admin + review
```

**Voice/PII gate (Silero VAD):** producers (ingest, simulator) write to
`audio_bursts_raw`; the **`ast_filter`** service (a Redis consumer group, may run
N replicas) forwards only non-voice bursts to `audio_bursts`. Voice bursts are
XDEL'd from Redis (+ an audio-free `voice_suppressed` audit) so human speech is
**never archived or scored**. Everything downstream still reads `audio_bursts`,
unchanged. The gate is **Silero VAD** (ONNX via onnxruntime, no torch): ~17
ms/burst on CPU (~290 sensors/replica), voice_score = peak per-frame speech
probability, drop at `>= 0.5`. Verified live: real speech → dropped, drone/
ambient/tones/silence → forwarded. (The dir is still named `ast_filter` for the
original AST transformer it replaced; `VOICE_BACKEND=ast`/`mock` still selectable,
but the lean image ships only Silero. Real phones go through HTTPS `ingest`, same
schema.)

## Components (each is its own dir + service)

| Dir | Role | In → Out | Lang | Status |
|---|---|---|---|---|
| `ast_filter/` | **voice/PII gate**: drops human speech; per-device audio heartbeat; voice→Cosmos `kind=voice` (not TAK) | `audio_bursts_raw` → `audio_bursts` (+ Redis `sensors:audio`, Cosmos) | Python | ✅ **deployed REAL** (`ast-filter:silero-v1`, **Silero VAD** ONNX, ~17 ms/burst; replaced AST transformer) |
| `simulator/` | fleet of fake phones; baked Shaw replay clips | — → `audio_bursts_raw` (Redis) | Python | 💤 **staged, shut down** (`simulator_enabled=false`; `=true`+apply to run) |
| `shaw_bridge/` | QST live-pull → ingest (Keycloak client-creds) | QST → ingest | Python | ✅ **deployed** (`drone-audio-shaw-bridge`, live-pull) |
| `webcam_bridge/` | public-webcam live audio → ingest (yt-dlp+ffmpeg decode, 16 kHz) | YouTube → ingest | Python | ✅ **deployed** (`drone-audio-webcam-bridge`, `webcam-bridge:v2`, `webcam_bridge_enabled=true`); pulls real Panama-feeder audio → ingest, confirmed in `sensors:audio` heartbeat |
| `phone/` | Android app: IoT Hub mgmt + twin/OTA, HTTPS audio | — → ingest + IoT Hub | Kotlin | ✅ **on real S8s** (PATRICK-003/004 connected) |
| `ingest/` | HTTPS burst receiver, optional bearer auth | HTTPS → `audio_bursts` | Python/FastAPI | ✅ **deployed** (`:v1`) |
| `resampler/` | antialias 16k→8k (soxr) | `audio_bursts` → `audio_bursts_8k` | Python | ✅ **deployed** (`:v1`) |
| `archiver/` | hourly FLAC blobs + manifest, sim/prod prefix | `audio_bursts` → Blob | Python | ✅ **deployed** (`:v2`, writing to Blob) |
| `detector/` | **Kilo Lani** primary (spectrogram CNN, 8 kHz) + seconds-over gate | `audio_bursts_8k` → `detection_candidates` | Python | ✅ **deployed REAL** (`detector:kilo-v1`, TF-CPU 2.21 + Kilo Lani CNN; batches windows natively). Angels Envy (YAMNet head) selectable via `DETECTOR_PRIMARY_MODEL=angels-envy` |
| `validator/` | **Ganon v4** validation (real argos-ganon template matcher); writes Cosmos | `detection_candidates` → `detections` + Cosmos | Python | ✅ **deployed REAL** (`validator:real-v1`) |
| `tak_publisher/` | detections → CoT XML → sink | `detections` → drop/file/tak | Python | ✅ **deployed** (`:v1`, drop sink) |
| `admin/` | operator dashboard: Status (detections), **Sensors (audio-delivery liveness)**, Registered | Cosmos + Redis (+ IoT Hub) | Python/FastAPI | ✅ **deployed** (`admin:v12`, HTTPS; Sensors page + IoT Hub registry) |
| `review/` | QST-analog operator UI (spectrogram/signatures/map) | Redis + Cosmos | Python/FastAPI | ✅ **deployed** (`:v3`, HTTPS) |
| `infra/terraform/` | all Azure IaC (one RG/state) | — | Terraform | ✅ **applied** |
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

## Adding an audio feeder (the generic pattern)

Any audio source — a phone, an SDR, a pull API, a public webcam, a file replay —
becomes a sensor by doing exactly one thing: **POST 5-second FLAC bursts to the
`ingest` HTTP endpoint** with the burst headers. ingest XADDs to
`audio_bursts_raw`, and from there the burst is indistinguishable from a phone's:
AST voice gate → `audio_bursts` → resampler/archiver/detector → validator → TAK +
Cosmos. You write *only* the source→bursts adapter; the whole cascade is reused.
Two reference feeders to copy: **`shaw_bridge/`** (pull API: QST windows) and
**`webcam_bridge/`** (live stream: yt-dlp→ffmpeg). Steps:

1. **Produce bursts.** Decode your source to **mono PCM**, chop into **5 s**
   chunks, encode each as **FLAC** (`soundfile`, `PCM_16`). 16 kHz is
   phone-native and ideal (the Angels-Envy detector path wants 16 k; the
   resampler makes 8 k for Kilo). Any rate works — set `x-sample-rate` honestly
   and the resampler handles it — but resample to 16 k in the feeder if you can.

2. **POST each burst** to `https://<ingest-fqdn>/v1/bursts`, body = raw FLAC
   bytes, `Content-Type: application/octet-stream`, with headers:
   `x-device-id` (your sensor id), `x-seq`, `x-captured-ms` (epoch ms),
   `x-sample-rate`, `x-duration-ms` (5000), `x-codec: flac`, `x-origin` (your
   fleet tag — see below), `x-site`, `x-lat`, `x-lon` (+ `x-session-id` optional;
   `Authorization: Bearer <token>` only if `INGEST_AUTH_TOKEN` is set — it isn't
   today). Reuse `webcam_bridge/.../ingest_client.py` verbatim. A 2xx = XADDed.

3. **Pick an `origin` tag** for the fleet (`device`/`sim`/`argos`/`webcam`
   exist). Non-`sim` origins get the prod 30-day Cosmos TTL; use `sim` if you
   want detections to self-expire in ~1 h.

4. **Define the IoT sensor(s)** (management-plane visibility — identity, twin
   tag, SoH, C2D). Copy `scripts/register_sensors.py`: it `az iot hub
   device-identity create` + twins `{origin, environment, fleet}`. The data path
   flows **without** this (no allowlist anywhere), but register so the device
   shows in admin/registry and can take commands. Bridge runs `MGMT_MODE=local`
   (logs SoH) until you mount the per-device `.conn` and flip to `iothub`.

5. **Deploy as a Container App.** Copy `infra/terraform/webcam_bridge.tf`: a
   no-ingress app, **count-gated on an `_enabled` bool** (staged off by default),
   `min=max=1` (one process drives the roster — never scale out), the user
   identity + ACR admin-cred fallback, and `lifecycle.ignore_changes` on the
   image. Build with `az acr build -r droneaudioacrmchmr -t <name>:v1 ./<dir>`,
   then **targeted apply** (`-target=azurerm_container_app.<name>
   -var=<name>_enabled=true -var=<name>_image=...`) so the count-gated Shaw
   bridge isn't destroyed. Roll new images out-of-band with
   `az containerapp update --image` (TF ignores image changes). Like
   `shaw_bridge`, feeders are **not** in the CI matrix — build manually.

**Gotchas** (learned from `webcam_bridge`): make the source read **non-blocking**
with a stall timeout + reconnect (a hung input must surface + recover, not block
forever); **capture child-process stderr** (yt-dlp/ffmpeg failures are otherwise
invisible); log a periodic burst **heartbeat** so steady state is observable;
verify the source actually carries audio (the SeeJH Jackson Hole cam streams a
muted track). For YouTube specifically, `yt-dlp` needs `--hls-use-mpegts` +
`--extractor-args youtube:player_client=android_vr` to dodge PO-token segment
403s. Confirm flow end-to-end via the admin `sensors:audio` heartbeat (note: it
lags by however far behind `ast_filter` is — see the backlog caveat in Status).

## Key decisions (the "why")

- **Two-stage cascade.** The primary detector (cheap/fast) proposes candidates;
  Ganon v4 (different modality — spectrogram template-match) validates on native
  audio. Independent modality = real second opinion, not a correlated re-vote.
  Proven: drones confirm (~0.84 corr), forced noise false-positives get
  vetoed (~0.008 corr → 0 detections).
- **Ganon is decoupled** because it's CPU-heavy/slow: separate service, bounded
  per-replica concurrency, KEDA-scales out on `detection_candidates` backlog —
  detector throughput is never coupled to Ganon latency.
- **Primary detector = Kilo Lani** (the deployed Argos spectrogram CNN), set by
  `DETECTOR_PRIMARY_MODEL=kilo`. It wants **8 kHz** input, so the detector reads
  the resampler's `audio_bursts_8k` stream directly (no upsample). Native per-clip
  threshold **0.35**, mean-over-windows. Unlike YAMNet it's a plain CNN, so
  `score_batch` stacks every 0.96 s window of every burst into ONE `model()` call
  (the sublinear/batched path). Reimplemented faithfully in
  `detector/models/kilo.py`; `kilo_selftest.py` gates the build by matching the
  original `run_inference` exactly (drone clip 0.85061). **Angels Envy** (YAMNet
  embeddings + clean trained head, 16 kHz) remains selectable via
  `DETECTOR_PRIMARY_MODEL=angels-envy` (falls back to `audio_bursts_8k`+upsample).
- **Storage:** audio is memory-only by default. The `archiver` optionally keeps
  hourly FLAC in Blob with a tiered lifecycle — `sim/` → Cold then **delete at
  ~48h** (cost proof, no spend); `prod/` → Hot→Cool(1d)→Archive(30d). Hourly
  batching (not per-burst blobs) keeps transaction cost negligible. Lookups are
  served by a Cosmos **audio catalog** + blob index tags, never by walking the
  store or rehydrating Archive — see **Audio archive — storage & lookup** below.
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

## Audio archive — storage & lookup

The archiver writes the audio once and indexes it three ways so you can always
answer "what audio do we have, and is it online?" **without walking the blob
store or paying Archive rehydration**.

**Blob layout** (container `audio`):
```
prod/<device>/<YYYY>/<MM>/<DD>/<HH>.flac           # AUDIO — Hot→Cool(1d)→Archive(30d)
sim/<device>/<YYYY>/<MM>/<DD>/<HH>.flac            # AUDIO — Cold then delete ~48h
manifests/<prefix>/<device>/<...>/<HH>.manifest.json   # METADATA — Cool, NEVER archived
```
The manifest lives under a **separate `manifests/` prefix** with its own
lifecycle rule (`manifests-cool-keep-online`): tier to Cool at 1 day but **no
archive, no delete**. This is deliberate — the audio's `prod/` archive rule can't
exclude a blob by suffix, so a sibling `prod/.../HH.manifest.json` would tier to
Archive with the FLAC and need rehydration to read. Keeping manifests on their
own prefix keeps per-hour metadata permanently online (they're ~1 KB each).

**Three lookup mechanisms** (content stays the blob's job; these are the index):

1. **Cosmos `audio_catalog`** (primary) — the archiver upserts one small doc per
   hourly FLAC: `id = <container>/<prefix>/<device>/<hour>.flac`, partition
   `/device_id`, with `hour_key` (`YYYYMMDDHH`), `blob_path`, `size_bytes`,
   `duration_s`, `burst_count`, `first/last_captured_ms`, `site`,
   `tier_at_write`, `tier`, `written_at_ms`. "What do we have for device X in
   window Y" is a single-partition range query on `hour_key` — milliseconds, no
   blob I/O. No container `default_ttl`; sim docs carry a per-doc `ttl` so they
   expire with their ~48h blobs. Writer reuses the shared identity's
   account-scoped Cosmos Data Contributor role.
2. **Blob index tags** (native fallback) — each FLAC is tagged
   `origin / device / day / site`. `Find Blobs by Tags` answers "what exists"
   across **any tier incl. Archive** with **no rehydration**, even if Cosmos is
   rebuilt or drifts. (Index tags are settable even on already-archived blobs.)
3. **Sibling manifest JSON** — the auditable per-burst detail (seq/timestamp/
   samples), online via the `manifests/` prefix.

**Availability (online vs needs-rehydration), fastest first:**
- **Derive from age — zero I/O.** Tier is a pure function of `written_at_ms` +
  the fixed policy (`<1d` Hot, `1–30d` Cool, `>30d` Archive). The catalog carries
  `written_at_ms`, so consumers compute current tier with no blob call.
- **Catalog `tier` field**, optionally kept exact by an Event Grid
  `Microsoft.Storage.BlobTierChanged` subscription (for manual re-tiers /
  in-flight rehydrations). *(Hook not wired yet — age-derivation is the default.)*
- **Native** `Find Blobs by Tags` / `List Blobs` — no rehydration, but O(n);
  the rebuild/audit path, not the hot path.

**Key fact:** in Azure, blob **metadata/properties/tags are readable on
Archive-tier blobs with no rehydration** — only downloading the FLAC *content*
triggers rehydration (hours + per-GB fee). So every "what / where / which tier"
question is a cheap transaction op or a Cosmos query; Archive retrieval is only
ever paid when you deliberately pull audio back for re-processing.

## Conventions

- **Model names:** every model gets a cool name. Primary detector =
  **Kilo Lani** (deployed; spectrogram CNN); **Angels Envy (AE)** (YAMNet head)
  is the selectable alternate. Validator = **Ganon** (argos-ganon, `../argos-ganon`).
- **`origin` tag** on every burst + IoT Hub device twin: `device` (phones),
  `sim` (simulator), `argos` (Shaw bridge), `webcam` (public-webcam bridge).
  Simulator data is tagged `sim` end-to-end (twin tag, stream field, `sim/` blob
  prefix, short Cosmos TTL) for the cheap self-deleting lifecycle. Non-`sim`
  origins (incl. `webcam`) get the prod 30-day Cosmos TTL.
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
managed identity, Cosmos (serverless + TTL), IoT Hub + DPS, a Container Apps
environment, and all apps — `ingest` (HTTPS), `detector`/`validator`/
`tak_publisher` (internal, KEDA redis-streams scalers), `admin`/`review` (HTTPS),
`simulator` + `shaw_bridge` + `webcam_bridge` (internal, 1 replica each). Flow:

```bash
export ARM_ENVIRONMENT=usgovernment ARM_SUBSCRIPTION_ID=90801063-ff19-42e4-ac07-e840b1368264
cd infra/terraform && terraform init
terraform apply -var-file=mchmr.auto.tfvars                  # placeholder images
ACR=droneaudioacrmchmr
for s in ingest detector validator tak_publisher admin review; do az acr build -r $ACR -t $s:v1 ../../$s; done
# Roll real images. The apps set lifecycle.ignore_changes on the image, so
# update them OUT OF BAND rather than via -var (TF won't push image changes):
for a in ingest detector validator tak-publisher admin review; do
  az containerapp update -g BattleLabAFTAC -n drone-audio-$a --image $ACR.azurecr.us/$a:v1; done
```

**Hard-won deploy gotchas (all fixed in the .tf):**
- **ACR pull:** `grant_acr_pull=false` (no role-assignment rights), so every app
  uses an **ACR admin-cred registry fallback** (ACR `admin_enabled`); the
  managed-identity registry hangs provisioning forever without AcrPull.
- **ingest probes** are gated behind `ingest_enable_probes` (off until the real
  image is up — the placeholder doesn't serve `/healthz`/`/readyz`).
- **Empty secrets 400.** A container-app secret can't have an empty value
  (`ingest_auth_token` is gated on non-empty).
- **Service images need their real deps installed**, not comment-only: admin/
  review/validator install `azure-cosmos`, `azure-identity`, **`aiohttp`** (the
  `.aio` clients need it); detector installs **`av`** (ffmpeg) — see below.
- **simulator/shaw_bridge** are pinned `min=max=1` (each is a single process
  driving the whole fleet/roster; scaling would duplicate it). Shaw bridge is
  `count`-gated on `qst_client_secret` — pass QST creds at apply (see Pointers).

CI (`.github/workflows/build-images.yml`) does the `az acr build` matrix via
OIDC; see `docs/CI.md` for federated-credential setup.

### Phone audio decode (detector) — real-device gotcha

The detector must decode bursts **codec-aware**, not assume FLAC: phones fall
back to raw int16 PCM when MediaCodec FLAC is unavailable, and when they *do*
emit FLAC its STREAMINFO frame-count is bogus (libsndfile → "array is too big" /
"psf_fseek failed"). `detector/consumer.py` branches on `codec`, block-reads,
and **falls back to ffmpeg (PyAV)** for anything soundfile can't read, then
**re-encodes every forwarded candidate to clean FLAC** so the validator (which
also `sf.read`s) never sees the phone's container.

## Status / what's live and what's NOT done (be honest)

**Live in Azure (usgovtexas compute, usgovvirginia data):** all 6 service apps
+ `simulator` + `shaw_bridge` are deployed on **real images** and Healthy. The
full chain is verified end to end: simulator/phones → Redis → detector
candidates → validator **CONFIRMED** → **Cosmos (201)** → admin/review. IoT Hub
+ DPS are in Terraform with 33 Shaw sensors + 2 real phones (PATRICK-001/002)
registered; the Shaw bridge live-pulls QST audio for the active SH stations.

Still open:
- **ML cascade is now REAL** (AST voice + Kilo Lani detector + Ganon validator). Earlier note (mock models) no longer applies
  (`auto` mode). Detector ships the Kilo Lani `.keras` baked in the image
  (`DETECTOR_PRIMARY_MODEL=kilo`); swap to Angels Envy with the `.keras` from
  `../yamnet-drone-detector/models/` + `DETECTOR_PRIMARY_MODEL=angels-envy`.
  Build a new image tag, `az containerapp update --image`, set `*_MODE=real`.
- **resampler + archiver** have proven code but **no cloud Container App yet**
  (so `audio_bursts_8k` for the review live-tap isn't being produced in cloud).
- **TAK** sink is `drop` (no endpoint yet).
- **Phone DPS path 401s** — phones use a **direct IoT Hub connection string**
  baked at build; the DPS symmetric-key enrollment still needs fixing. OTA needs
  a release `signingConfig` + an APK Blob container.
- **`webcam_bridge`** (public-webcam live audio → ingest, `origin=webcam`,
  yt-dlp+ffmpeg → 16 kHz FLAC) is **DEPLOYED** (`drone-audio-webcam-bridge`,
  `webcam-bridge:v2`, applied via `-target` so the count-gated Shaw bridge was
  untouched). IoT device `WEBCAM-PANAMA-FEEDER` registered (`origin=webcam`).
  Confirmed end-to-end: real Panama-feeder audio → 16 kHz FLAC → ingest →
  `audio_bursts_raw` → `sensors:audio` heartbeat. Roster ships one feed
  (`WEBCAM-PANAMA-FEEDER`, Cornell fruit feeder — **confirmed live audio**); the
  originally-requested SeeJH `WEBCAM-JACKSON-HOLE` was **dropped** (audio track
  dead silent ~-90 dB). yt-dlp needs `--hls-use-mpegts` + `--extractor-args
  youtube:player_client=android_vr` (`WEBCAM_YTDLP_CLIENT`, default set) — other
  clients hit PO-token segment 403s. Not in the CI matrix (build via
  `az acr build`, like `shaw_bridge`).
- **Voice gate throughput — RESOLVED (Silero VAD).** The old AST transformer was
  ~2.5 vCPU-s/burst (~0.3-0.5 burst/s/replica), so on 1 replica it fell ~33 min
  behind and `audio_bursts_raw` (`maxlen=2000`) trimmed bursts before processing
  (silent loss). Replaced with **Silero VAD** (`ast-filter:silero-v1`, ONNX/
  onnxruntime, no torch): **~17 ms/burst, ~59 burst/s/replica (~290 sensors)**.
  Backlog cleared from ~33 min to ~0 in under a minute; service right-sized to
  **0.5 vCPU / 1Gi / min=1** (was 2/4Gi/min4). The fleet-wide audio-loss risk and
  the ~30-min new-sensor lag are gone. The two scaling fixes from the AST era
  remain in place and still correct: per-replica unique consumer names
  (`AST_CONSUMER`=hostname) so the group distributes if KEDA scales out, and the
  `var.ast_filter_min_replicas` knob. (KEDA still uses a PEL trigger, not lag —
  irrelevant now that one replica has ~150x headroom; revisit only if a much
  heavier gate returns. Redis-7 `lagCount` note still applies for other streams.)
- **No git remote** configured — commits are local on `main`.
- **QST creds live OUTSIDE this repo** at `../yamnet-drone-detector/.env`
  (`QST_*`); they are NOT committed. Pass them at `terraform apply` for the Shaw
  bridge (see Pointers).

## Review plane — `review/` (the QST analog)

A read-mostly **operator review** service modeled on Argos **QST** ("Quick
Spectrogram Tool"; reverse-engineered in `../qst-extracted`). One FastAPI app
serves a static SPA **and** its `/api/*` **and** a live WebSocket — QST's
single-process monolith shape — reading the **Redis** data plane for live audio
and **Cosmos** for detections + signatures. The browser does the FFT; the server
never computes spectra. Three capabilities:

- **Live spectral streaming** — `GET /api/ws/live?device_id=&site=` taps
  `audio_bursts_8k` and **pushes raw FLAC bursts**; the browser decodes + FFTs
  them into a rolling tail (QST's `live_tail_incremental`). The tap is an
  **ephemeral `XREAD` from `$`**, never a consumer group, so it can't steal/ACK
  bursts from `detector`/`archiver`. Audio stays memory-only.
- **Signature library** — `GET/POST/DELETE /api/signatures`. The one piece of
  **app-owned, durable, mutable** state (why QST needs SQL). Cosmos container
  `signatures`, partition `/site`, **no TTL** (signatures persist — unlike the
  TTL'd `detections` container). Reuses the shared managed identity
  (`drone-audio-ingest-id`; Cosmos Data Contributor is account-scoped). Label
  vocabulary (`signalType`/`sourceType`) served from `/api/config/label-fields`.
- **Detection browse / map / timeseries** — `/api/detections[/facets]`,
  `/api/map/detections[/timeseries]` over the `detections` store (Redis local,
  Cosmos prod). **Open tension:** that container's ~1 h TTL means browse/map only
  sees the last hour — a real history view needs a longer-retention container or
  a bumped TTL (a data-layer decision, unresolved).

**Deploy.** `infra/terraform/review.tf` is an external HTTPS Container App
(mirrors `admin`) carrying the `redis-url` secret (for the live tap) +
`REVIEW_COSMOS_*`. It defaults to **`min_replicas = 1`** (not scale-to-zero) so
the live WebSocket isn't dropped by idle-down; set `review_min_replicas=0` for
REST-only use. Image via the CI matrix (`review` added to
`.github/workflows/build-images.yml`) or
`az acr build -r <acr> -t review:v1 ../../review`, then
`terraform apply -var="review_image=$ACR/review:v1"`. Output: `review_url`.
Config env prefix is **`REVIEW_`** (`src/review/` layout; mock/local-by-default:
Redis detections + in-memory signatures, no Azure dependency).

**Status:** ✅ **deployed** (`review:v3`, HTTPS, Cosmos-connected, HTTP 200).
Live tap of `audio_bursts_8k` is wired but currently dry (no cloud resampler
yet). Production SPA should become a Vite/React build fronted by Static Web Apps
/ CDN rather than served `no-store` through the API as QST does.

## Deployed footprint (sizing / cost basis)

Container Apps (Consumption, usgovtexas). Always-on cost = `min` replicas
running 24/7; `max` is the KEDA ceiling under load.

| App | vCPU | Mem | min | max | notes |
|---|---|---|---|---|---|
| ast-filter | 0.5 | 1Gi | 1 | 6 | REAL Silero VAD (ONNX, ~17 ms/burst; was 2.0/4Gi/min4 for AST) |
| detector | 2.0 | 4Gi | 1 | 6 | REAL Kilo Lani (TF-CPU spectrogram CNN, 8 kHz) |
| validator | 1.0 | 2Gi | 1 | 4 | REAL Ganon (scipy/skimage) |
| ingest | 0.5 | 1Gi | 1 | 5 | HTTPS |
| resampler | 0.5 | 1Gi | 1 | 3 | |
| archiver | 0.5 | 1Gi | 1 | 1 | |
| shaw-bridge | 0.5 | 1Gi | 1 | 1 | |
| review | 0.5 | 1Gi | 1 | 2 | intended scale-to-zero (var=0); live currently min=1 — reconcile |
| tak-publisher | 0.25 | 0.5Gi | 1 | 2 | |
| admin | 0.5 | 1Gi | 0 | 2 | scale-to-zero |
| simulator | 0.5 | 1Gi | — | — | staged OFF (count=0) |
| webcam-bridge | 0.5 | 1Gi | — | — | staged OFF (enabled=false); 1 thread/feed, yt-dlp+ffmpeg |

Always-on baseline (sum of `min` replicas): **~6.5 vCPU + ~13.5 GiB** running
24/7. Since the voice gate moved to Silero VAD (0.5 vCPU / 1Gi), the **detector**
(Kilo Lani, 2 vCPU / 4Gi) is now the lone heavy always-on service and the next
per-burst cost target. KEDA scales the consumers out on burst/backlog, so real
cost > baseline under load.

Backing resources (usgovvirginia unless noted):
- **Redis** Standard **C1** (1 GB) — fixed monthly.
- **Cosmos DB** serverless — billed per RU consumed + stored GB (low: TTL'd
  detections + tiny signatures).
- **IoT Hub** **S1 × 1 unit** (~400k msgs/day/unit; SoH @ 60s for the fleet).
- **Storage** Standard_LRS, Hot + tiered lifecycle (sim→Cold→delete 48h;
  prod→Hot→Cool→Archive) — small, hourly-batched FLAC.
- **ACR** Basic.
- **Log Analytics** — per-GB ingestion of all Container Apps logs (can be a
  non-trivial line item at this app count; trim log verbosity to control).
- Container Apps **environment** (usgovtexas) — no charge itself; apps bill on usage.

Full line-item model + totals: **`docs/COST_MODEL.md`**. In short, apply the **Azure Government** price sheet for each
SKU (Container Apps active vCPU-s + GiB-s, Redis C1, IoT Hub S1, Cosmos
serverless RU + storage, Storage GB + ops, Log Analytics GB). Gov rates differ
from commercial; use the Gov pricing pages, not the public calculator defaults.

## Pointers

- GCP reference (read-only): `../drone-audio-sensor`
- Ganon (validator modality): `../argos-ganon`
- YAMNet / Angels Envy training + model artifacts: `../yamnet-drone-detector`
- **QST (Shaw) creds** (Keycloak client-credentials, NOT in this repo):
  `../yamnet-drone-detector/.env` — `QST_KC_URL/REALM/CLIENT_ID/CLIENT_SECRET/
  API_BASE`. Apply the Shaw bridge with them:
  ```bash
  ENV=../../../yamnet-drone-detector/.env; get(){ grep "^$1=" "$ENV"|cut -d= -f2-; }
  terraform apply -var-file=mchmr.auto.tfvars \
    -var="shaw_bridge_image=droneaudioacrmchmr.azurecr.us/shaw-bridge:v1" \
    -var="qst_client_id=$(get QST_CLIENT_ID)" -var="qst_client_secret=$(get QST_CLIENT_SECRET)" \
    -var="qst_kc_url=$(get QST_KC_URL)" -var="qst_realm=$(get QST_REALM)" -var="qst_api_base=$(get QST_API_BASE)"
  ```
- CI setup: `docs/CI.md`

---

> **Maintenance:** this file is the source of truth — **update it in the same
> change whenever the repo's architecture, components, deploy flow, or status
> change** (new service, new image roll, IaC change, a fixed/!done item). Keep
> the component table statuses and the Status section honest and current.
