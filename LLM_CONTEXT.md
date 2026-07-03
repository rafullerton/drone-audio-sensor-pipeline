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
- **Two-region split.** Registry/Log Analytics/Storage live
  in **usgovvirginia** (`var.location`). The **compute plane** — Container Apps
  environment + Redis — is in **usgovtexas** (`var.compute_location` in
  `mchmr.auto.tfvars`) because usgovvirginia AKS capacity repeatedly failed.
  **Cosmos is also in usgovtexas** (migrated 2026-06-11 to co-locate with the
  validator's confirm path; account renamed `drone-audio-detections-mchmr-tx`).
  Cross-region writes (Texas compute → Virginia Blob) are low-volume
  and fine. **(IoT Hub was the other Virginia management resource; it is
  DECOMMISSIONED — see the cutover note. The device registry is now the Cosmos
  `device_keys`/`device_slots` containers, in Texas with the rest of Cosmos.)**
  **Cosmos/Log Analytics location is force-new** — and serverless
  Cosmos is **single-region**, so relocating Cosmos again means a new account +
  data copy + app repoint (see Status), never an in-place apply.

## Pipeline (end to end)

```
 phones / simulator / bridges (shaw, webcam)
   │  16 kHz audio, 5-second FLAC bursts
   ├── management ──▶ signed HTTPS endpoints on ingest (NO IoT Hub):
   │                    enroll/rotate /v1/enrollment/* · SoH /v1/soh · config+OTA+commands /v1/device-config
   │
   └── data: HTTPS POST ──▶ ingest ──XADD──▶ Redis: audio_bursts (16k, memory-only)
                                                │  FOUR PARALLEL consumer groups read audio_bursts:
        ┌───────────────────┬───────────────────┼──────────────────────┬─────────────────────────────────────────┐
        │ grp "detector"    │ grp "resampler"   │ grp "archiver"       │ grp "ast" = voice_filter  (SIDECAR — parallel,
        ▼                   ▼                   ▼                      ▼   not in series ahead of the detector)
   detector = Angels    audio_bursts_8k     Azure Blob (hourly FLAC,  Silero VAD scores voice → writes verdict
   Envy Triple Oak      (8k, for Kilo)      sim/ + prod/ tiered).     voice:<msg_id> (TTL) + audit + Cosmos kind=voice.
   (YAMNet, 16 kHz,                         At flush, joins           Voice scoring is OFF the detection hot path —
    −50 dBFS RMS floor)                     voice:<msg_id> by burst   nothing reads the verdict until archive time.
        │ gate fires                        id → strips a voice burst
        ▼                                   unless a confirmed detn ±60 s
   Redis: detection_candidates
        │ grp "validator"
        ▼
   validator = GANON v6p "Phantom" (template match + RF TP/FP gate; Kilo selectable)
   confirm ──┬──▶ Redis: detections ──▶ tak_publisher ──CoT/TCP──▶ tak_receiver (admin TAK tab)
             └──▶ Cosmos DB (per-origin TTL: sim 1h / prod 1y)  ──▶ admin
                        ▲                                            └──▶ QST web app (front end SPA + back end API)
   audio_bursts_8k ─ ─ ─┼─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─ ─▶ QST Live spectrogram (XREAD tap)
                        │  QST = co-tenant operator web app (NOT in this repo's TF): reads the shared Cosmos
                        │  (detections + qst_users/qst_audit/qst_signatures). Distinct from the upstream QST
                        │  audio source the Shaw bridge pulls from.
```

**Voice/PII gate (Silero VAD) — SIDECAR, not in series; strip at archive:**
producers (ingest, simulator, bridges) write straight to `audio_bursts`. The
**`ast_filter`** service (a Redis consumer group `ast`, may run N replicas) is
just **one of four parallel consumers** of `audio_bursts` (alongside detector /
resampler / archiver) — it scores voice and writes a per-burst verdict
(`<0|1>:<score>`) to a TTL'd Redis key **`voice:<msg_id>`** keyed by the
audio_bursts stream entry id. It **forwards no audio and deletes no stream
entries** (the stream is length-trimmed by the producers' `MAXLEN`). **Why
sidecar, not serial:** the only consumer of the voice verdict is the archiver, at
archive time — so putting the gate's ~17 ms scoring *ahead* of the detector
(the old `audio_bursts_raw` → tag → `audio_bursts` relay) added latency to the
detection hot path for a result nothing reads until hours later. As a parallel
consumer the detector sees a burst the instant a producer XADDs it. The gate also
no longer **drops** anything: a sustained drone tone can fool Silero into a
sustained-speech run, and the old XDEL gate was **dropping real drones as voice**
before they could be detected. **PII is enforced at archive:** the `archiver`
**joins `voice:<msg_id>` by stream id at flush** (the gate scored it in ms; the
bucket is held the hourly window + grace, so the verdict is always present) and
strips a voice burst from the Hot blob unless a **confirmed detection** lands
within ±60 s on that device (`VOICE_SUPPRESSION_SECONDS`). A burst with **no
verdict at flush** (gate outage / TTL expired) is **fail-closed** = treated as
voice (`ARCHIVER_VOICE_FAIL_CLOSED`, default on; kept only if detection-covered).
Redis is memory-only (never disk), so transit there is fine; the blob is the
persistent surface and that's where voice-without-a-detection is removed. The gate
is **Silero VAD** (ONNX via onnxruntime, no torch): ~17 ms/burst on CPU (~290
sensors/replica). voice_score = **sustained** speech (longest run of consecutive
speech frames / `VOICE_SPEECH_REF_SECONDS`, capped 1.0), flag at `>= 0.5`. (Dir is
still named `ast_filter` for the original AST transformer; env prefix stays
`AST_*`; `VOICE_BACKEND=ast`/`mock` still selectable, lean image ships only
Silero. Real phones go through HTTPS `ingest`, same schema.)

## Device signing (Barrel Proof) — transport-neutral phone identity

**Status (2026-06-22): this IS the management plane — IoT Hub fully DECOMMISSIONED
2026-06-20 (both hubs deleted).** Barrel Proof signing + the signed management
endpoints (enroll/rotate/SoH/config) are the production identity, recovery, and
control plane — there is no IoT Hub, DPS, device twin, C2D, or D2C telemetry
anywhere. Both GRANITE phones run IoT-free and verify end-to-end on real Galaxy S8
hardware (GRANITE-004 direct, GRANITE-003 via the GCP gateway). Enforce is
**per-origin** (phones `GRANITE-*` MUST sign; token feeders exempt — see modes).
Merged to `main` (PRs #3, #4). Plan:
`docs/DEVICE_SIGNING_ARCHITECTURE_PLAN.local.md` (gitignored, local-only).

**Codewords (whiskey theme; see memory `device-signing-codewords`):**
- **Bonded** — the phone app (signs each burst/SoH with its Android-Keystore P-256 key)
- **Rickhouse** — the enrollment service (`/v1/enrollment/{challenge,register,status,rotate}`)
- **Barrel Proof** — the signed protocol (ES256 compact JWS in `X-Device-JWS`; the signed burst manifest binds the audio via `audio_sha256`)
- **White Dog** — a pending (un-approved) phone in the enrollment review queue (admin **Pending Phones** page)
- **Proofmark** — the device fingerprint (`kid` = base64url(SHA-256(SPKI)))

**Why:** replace IoT-Hub-bound identity with a transport-neutral cryptographic one,
so a phone's audio/SoH is provably from that device regardless of how it reaches
Azure (direct, GCP relay, future AWS relay). **It also REPLACED IoT Hub outright**
(2026-06-20 cutover): identity, key rotation, SoH, config/OTA/commands, and the
durable recovery anchor all moved onto these signed endpoints + the Cosmos registry.

**Management endpoints (all on `ingest`, all device-signed; Azure-signed ACKs):**
- **Enrollment (Rickhouse):** `/v1/enrollment/{challenge,register,status,rotate}`.
  Knox batch OTP → auto-accept; field / no-OTP → manual **Pending Phones** approval
  in admin. `EnrollmentProvisioner` (phone) reads the Knox managed-config OTP via
  `RestrictionsManager` and enrolls.
- **Key rotation (KeyRotator, phone):** learns key expiry via `/v1/enrollment/status`,
  rotates BEFORE expiry — the new pubkey is signed by the current key → `/v1/enrollment/rotate`
  → Azure-signed ACK (dual-key handoff; old revoked only after the new confirms).
- **SoH (SohUploader, phone):** signed `POST /v1/soh` → Redis `sensors:soh` (incl.
  `appVersion`). Replaces the old twin reported-properties SoH.
- **Config / OTA / commands (ConfigPoller, phone):** Azure-signed `POST /v1/device-config`
  carries capture on/off, `soh_interval`, `config_version`, `key_expires_at`, the OTA
  descriptor, and remote commands (wipe/reboot). Replaces twin `desired` + C2D + IoT OTA.
- **Burst signing:** `X-Device-JWS` (ES256 compact JWS; `audio_sha256` binds the body);
  atomic Lua replay/dedup on the ingest side.

**Flow:** Bonded signs the burst manifest (device_id, message_id, per-boot boot_id,
sequence, captured_ms, sample_rate, duration_ms, codec, lat/lon/alt, audio_sha256)
→ `X-Device-JWS` → [relay forwards it opaquely] → ingest verifies (resolve Proofmark
`kid` via the Cosmos registry cache → ES256 verify → device-binding check →
recompute `audio_sha256`). On success the burst is stamped `signature_verified=1`.

**Enforcement (PER-ORIGIN — LIVE):** `INGEST_VERIFY_SIGNATURE=1`,
`INGEST_REQUIRE_SIGNATURE=0` (global require off), and the per-origin gate
**`INGEST_ENFORCE_SIGNED_PREFIXES=GRANITE-`** — **phones (`GRANITE-*`) MUST sign**
(401 on bad/absent, 409 replay, atomic Lua replay path); **token feeders are exempt**
(`ARGOS-SH*` Shaw, webcam, `GOV-*`) and stay bearer-token-auth. This per-origin
split is what let enforce go live without 403'ing the Shaw/gov/webcam feeders. (The
earlier global-SHADOW mode — verify+stamp, never drop — is superseded by per-origin
enforce; `INGEST_VERIFY_SIGNATURE`/`signature_verified`/`sensors:keystate` stamping
still apply to every origin.)

**Registry (two-model, Cosmos `drone` DB):** `device_slots` (PK `/device_id` →
active_kid/pending_kid) + `device_keys` (PK `/kid` → public_key_jwk, status,
attestation_level). OTP redemption is an **atomic ETag conditional write** (first
kid wins the slot; same OTP + different kid = incident). Rotation = signed dual-key
handoff (old revoked only after the new confirms). Hot path uses an in-memory
`kid→key` cache (`CachedKeyResolver`); ingest reads Cosmos passwordless via the
shared managed identity. Code: `ingest/{signing,registry,cosmos_registry,verify,enrollment,deps}.py`.

**Relay (opaque):** `gateway/app.py` forwards `X-Device-JWS` in `FORWARD_HEADERS`
(never parses/mints it). Found live 2026-06-20: the gateway dropped the header
until this was added → a gateway-funneled phone couldn't be verified; the ArgosUAT
Cloud Run `burst-gateway` was redeployed with the fix.

**Admin:** per-device Barrel Proof **stoplight** on the Sensors page (🟢 verified /
🔴 signature-present-but-failed / 🟡 unsigned), from `sensors:keystate` (ingest stamps it).

**Crypto spine:** Kotlin `Es256Jws`/`DeviceJws` ↔ Python `ingest/signing.py` share
fixed vectors (`test-vectors/device_signing_vectors.json`). Kotlin 19 tests / Python 64.

**Out-of-band drift:** ingest signing env (`INGEST_COSMOS_ENDPOINT`/`VERIFY_SIGNATURE`/
`MANAGED_IDENTITY_CLIENT_ID`) is set out-of-band (TF-reconcile before a full apply);
the operator principal holds a Cosmos Built-in Data Contributor grant for bring-up
registration (revocable).

**Done since the cutover (2026-06-20):** Bonded now does the full enrollment
handshake (`EnrollmentProvisioner` ← Knox managed-config OTP → `/v1/enrollment/*`;
no more manual bring-up key registration), `KeyRotator` rotates keys live, and the
**simulator signs through ingest** (`SIM_SIGNED=1`) for rolling/expired-key testing.
**Open (next build):** JWE-wrapping the OTP (so a relay can't read it), real
attestation verification, and the Easy-Auth-gated admin OTP-issuance API remain.

## Components (each is its own dir + service)

| Dir | Role | In → Out | Lang | Status |
|---|---|---|---|---|
| `ast_filter/` (→ **voice_filter**) | **voice SIDECAR scorer** (parallel consumer of `audio_bursts`, not a gate): scores voice, writes per-burst verdict `voice:<msg_id>` (TTL) for the archiver; per-device audio heartbeat; voice→Cosmos `kind=voice` + audit (observability). Forwards no audio, deletes no entries | `audio_bursts` (grp `ast`) → `voice:<msg_id>` keys (+ Redis `sensors:audio`, `voice_suppressed` audit, Cosmos) | Python | ✅ **deployed REAL — sidecar ROLLED 2026-06-18** (`voice-filter:sidecar-v1`, app **`drone-audio-voice-filter`**, **Silero VAD** ONNX, ~17 ms/burst; `AST_BATCH_COUNT=50`; Redis-6.0 PEL reclaim). Now a **parallel consumer** (grp `ast`) on `audio_bursts` — the old serial `audio_bursts_raw`→tag→`audio_bursts` relay ahead of the detector is retired; producers (ingest/sim) write `audio_bursts` directly. **Ack-after-durable-verdict** (`5e37c06`): a burst is XACKed only once its `voice:<msg_id>` verdict is written (else left in PEL for reclaim retry; undecodable → explicit fail-closed verdict) so the archiver's fail-closed strip can't silently delete healthy audio. Source dir, TF vars (`ast_filter_*`), env prefix (`AST_*`), group (`ast`) unchanged |
| `simulator/` | **stress-test rig**: fleet of fake phones; baked Shaw replay clips; **realistic SoH**; signs like a real phone | — → `audio_bursts` (Redis, signed) + signed `/v1/soh` | Python | ⏹ **DISABLED in cloud 2026-07-02** (app deleted; kept in repo, baked clips now tracked via **Git LFS** under `simulator/data/`; re-enable with `-var=simulator_enabled=true`). Was running 10 sensors (`BLANTONS-001..010 @ Buffalo Trace distillery`, Frankfort KY 38.2009/-84.8731 ~140 m, site `Buffalo Trace`, `origin=sim`). **IoT-FREE post-cutover (2026-06-20):** `SIM_MGMT_MODE=local` (no IoT Hub, no twins) and **`SIM_SIGNED=1`** — the sim signs BOTH bursts AND SoH exactly like a real phone (Barrel Proof), with a **status-learn key model** (learns expiry via `/v1/enrollment/status`; no force-rotate on boot). The fleet is ringed around Buffalo Trace **with altitude** (burst field `alt`). **`origin=sim` is the archive-prevention flag** (archiver `SKIP_ORIGINS` defaults include `sim` ⇒ simulated audio is **never archived**); the sim site is shown (admin no longer collapses sim to R&D). **Per-device clip override:** `SIM_AUDIO_SAMPLE_CLIP_DIR_OVERRIDES` (e.g. `BLANTONS-002 → /app/data/sim_shaw_empty_4h`). **Realistic SoH:** each fake phone runs a stateful `DeviceHealth` model (`device.py`) evolving per heartbeat — battery discharges idle / recharges below ~18 %; temp drifts warmer while charging, back to ambient idle; seeded out of phase. SoH fields (`batteryPercent`/`batteryTemperatureDeciC`/`charging`/`networkType`/`wifiRssiDbm`/`cellularRssiDbm`/`sohReportedAtMs`) post via the signed `/v1/soh` endpoint → `sensors:soh` (the admin reads these). `networkType=wifi`; the sim simulates both wifi + cell RSSI so both render. **Historical (pre-cutover, GONE):** the old narrative — `set_charging` C2D / direct-method, `SIM_MGMT_MODE=iothub` + `SIM_MGMT_CONN_JSON`, registering sim phones in the prod hub for visibility, twin reported-properties SoH — is obsolete (no IoT). The 500-sensor `staggered-v1` image stays in ACR for stress tests (1k runbook `docs/STRESS_TEST_1K.md`) |
| `shaw_bridge/` | QST live-pull → ingest (Keycloak client-creds) | QST → ingest | Python | ⏹ **DISABLED/removed 2026-07-02** — the upstream **Argos/QST remote (`qst.project-argos.com`) is permanently DOWN** (pulls fail on DNS resolution); app deleted, count-gated off (empty `qst_client_secret`). Archived Shaw audio in blob storage is a separate, healthy path (written by the archiver, not this). History: was ✅ deployed (`shaw-bridge:argos-v1`, live-pull; **RENAMED 2026-06-20: device ids `ARGOS-SHAW-SH###` → `ARGOS-SH###`** — "SHAW" dropped from the data-plane id (a captured device shouldn't name its site); the **site label keeps "Shaw"** and admin `normalize_site` keys Shaw on the label / `ARGOS-` family. Ingest allowlist owner `ARGOS-SHAW-*` → `ARGOS-SH*` (covers old+new for a no-drop cutover); 33 IoT identities renamed `ARGOS-SHAW-*`→`ARGOS-*`; stale `ARGOS-SHAW-*` Redis heartbeats cleaned. `device_id_for` in `locations.py`. **2026-06-15 clean-WAV fix:** `qst.py fetch_audio` now pulls the EXTERNAL **`/api/v1/audio`** (clean RIFF/WAVE; sample rate from the `fmt` chunk), NOT the internal **`/api/stream/audio`** whose FRAMED binary/JSON frame headers leaked into the PCM as full-scale spikes = the **clicks / vertical lines**. Verified live SH006: stream-as-int16 = 56 spikes (header length fields 257/284 as samples) vs `/api/v1/audio` 0 spikes; post-deploy Shaw bursts all clean. Canonical fix in `jwehlen-cell/qst-client` (`qst.py` gitignored here, staged at build). **Archived pre-fix `prod/ARGOS-SHAW-*` FLAC still carry the clicks — re-backfill pending (Status).** Prior: `SHAW_WINDOW_SECONDS=120` > `POLL=15` for catch-up headroom — window==poll drifted live stations hours behind. **2026-06-13 odd-byte fix:** `qst.py fetch_audio` now trims an odd trailing byte before `np.frombuffer(<i2)` and swallows QST 404 as "no audio" — previously every odd-length QST response crashed the pull, was caught as a generic failure, and the cursor skipped the whole window, silently dropping ~half of every active station's audio. **Closer-to-live (same day):** `SHAW_LAG_SECONDS` 45→**20** (freshest burst ~27 s old vs ~55 s); made lossless by a cursor rule that **waits** (doesn't advance) on a partial sub-burst sliver at QST's frontier — cursor only **skips** on a *confirmed-empty* (404/empty) window, holds on a transient error, advances on real bursts. **Paced emission (`shaw-bridge:paced-v1`):** when caught up to the frontier the bridge now spaces each burst's POST ~`burst_seconds` apart (`PACE_EMISSION`/`PACE_MAX_BURSTS`) instead of dumping a poll's worth at once — bursts ARRIVE one-per-5 s like a phone, so the review/QST **Live** spectrogram renders a smooth stream instead of clumps-with-black-gaps; a backlog > `PACE_MAX_BURSTS` still flushes fast so catch-up is never throttled (trailing poll-wait absorbs the pacing time). Costs ~10 s of edge freshness (~40 s vs 27 s) for smoothness) |
| `webcam_bridge/` | public-webcam live audio → ingest (yt-dlp+ffmpeg decode, 16 kHz) | YouTube → ingest | Python | ⏹ **staged OFF** (stopped 2026-06-12; app destroyed via `webcam_bridge_enabled=false`). Image `webcam-bridge:v2` stays in ACR; re-enable with `-var=webcam_bridge_enabled=true -var=webcam_bridge_image=...` targeted apply (Panama-feeder roster + yt-dlp flags unchanged) |
| `gov_receiver/` | **PERMANENT gov blob→Redis ingress** (blob/SAS path chosen 2026-07-02; A/B done) for a government `zip{json,wav}` feed. **SAS/blob path (production):** polls `govinboundmchmr/inbound` for **any `*.zip`** → download → unzip → 5 s FLAC bursts → device `<src>-SAS`, origin `gov` (archived), then **deletes the blob**. **DIRECT path (retained fallback, unused):** `HTTP POST /gov/upload` → `<src>-RDS`, origin `gov-noarchive` (not archived). Sender writes with a **6-month container write-SAS** (create+write, https, expires 2027-01-02, delivered out-of-band encrypted + separate passphrase); the poller lists/reads/deletes with the **account key**, independent of the SAS | blob `inbound` (+ `POST /gov/upload`) → `audio_bursts` | Python | ✅ **deployed + TF-managed** (`drone-audio-gov-receiver`, **imported into state 2026-07-02**, `ignore_changes=[image,env,secret]` so apply can't revert/destroy it — PR #43). Blob backend (account+container) is **out-of-band, preserve**. `GOV-*` ids token-auth (signature-exempt). **⚠️ ToDo #1: pause `poll_blob` until real packets can be inspected** — it consumes+deletes on a 3 s loop |
| `phone/` (codeword **Bonded**) | Android app: **IoT-FREE** signed mgmt + HTTPS audio. Signs each burst (`X-Device-JWS`) + SoH; `EnrollmentProvisioner` (Knox managed-config OTP → `/v1/enrollment/*`), `KeyRotator`, `SohUploader` → `/v1/soh`, `ConfigPoller` → `/v1/device-config` (capture on/off, OTA, commands) | — → ingest (signed bursts + signed mgmt endpoints) | Kotlin | ✅ **on real S8s** (**GRANITE-003/004** — PATRICK phones renamed to the GRANITE codeword). `AppConfig.iotEnabled=false`, `IotHubManager` gated off (no IoT Hub/DPS/twin/C2D). **Capture start/stop is cloud-only via the signed `/v1/device-config`** (NOT C2D anymore) |
| `ingest/` | HTTPS burst receiver + **the management plane** (signed `/v1/enrollment/*`, `/v1/soh`, `/v1/device-config`); **per-device bearer auth** for token feeders + **per-origin signature enforce** for phones | HTTPS → `audio_bursts` (+ `sensors:soh`, Cosmos registry) | Python/FastAPI | ✅ **deployed REAL-AUTH + Barrel Proof ENFORCE (per-origin)** — `INGEST_VERIFY_SIGNATURE=1`/`INGEST_REQUIRE_SIGNATURE=0` + **`INGEST_ENFORCE_SIGNED_PREFIXES=GRANITE-`** (phones MUST sign or 401; `ARGOS-SH*`/webcam/`GOV-*` feeders stay token-auth). Verifies `X-Device-JWS` + stamps `signature_verified`/`sensors:keystate`; hosts the enroll/rotate/SoH/config endpoints (replaces IoT Hub). Writes `audio_bursts` directly. `INGEST_AUTH_TOKENS` + `INGEST_ENFORCE_SIGNED_PREFIXES` + signing env set out-of-band — see "Device signing" + Status |
| `resampler/` | antialias 16k→8k (soxr) | `audio_bursts` → `audio_bursts_8k` | Python | ✅ **deployed** (`resampler:8kbuf-v1`; **`DEST_MAXLEN` 100→2000** — `audio_bursts_8k` is fleet-wide and the review **Live** tap is its only consumer; at 100 the whole fleet churned the buffer in ~26 s so a single station was usually absent from the Live-tap backfill → blank spectrogram. 2000 holds several minutes fleet-wide (~40 MB 8k FLAC on the C1)) |
| `archiver/` | hourly FLAC blobs + manifest, sim/prod prefix; **at flush joins the voice gate's `voice:<msg_id>` verdict by stream id, then strips a voice burst unless a confirmed detection within ±60 s** (reads the `detections` Cosmos container; missing verdict ⇒ fail-closed) | `audio_bursts` (+ `voice:<msg_id>`) → Blob | Python | ✅ **deployed** (`archiver:skipsim-v1`, writing to Blob). **2026-06-20: `SKIP_ORIGINS` defaults to `sim`** — simulated audio is NEVER archived (acked + dropped, no blob/catalog; detection still runs). **Verdict-join LIVE 2026-06-18** with the voice sidecar (`ARCHIVER_VERDICT_PREFIX`/`ARCHIVER_VOICE_FAIL_CLOSED=true`): at flush MGETs `voice:<msg_id>` per burst; a present verdict sets is_voice, a missing one is fail-closed (treated as voice). Also carries the hourly-blob **dedup fix** (`HourBucket.add` dedups by stream id; reclaim idle-threshold raised above the bucket window) — stopped the ~2.5× duplication. **Auto-enroll (2026-07-03, `archiver:autoenroll-v1`):** at flush, token feeders in `AUTO_ENROLL_ORIGINS` (default `gov`) are registered into `device_slots` as **keyless "slot" docs** (`auth=token`, `active_kid=null`, `auto_enrolled`) — create-if-absent, cached per process — so a gov station (e.g. `HNL01`) shows in admin **Registered**. The admin renders keyless token slots as `key_state=token` (not a green "active"). The internet-facing gov_receiver stays unprivileged (no Cosmos) |
| `tier_sync/` | reconcile `audio_catalog.tier` against real blob tiers (hourly poll; no rehydration) | Blob props → Cosmos | Python | 🟡 **built, NOT deployed** — evaluate (Event Grid blocked: `Microsoft.EventGrid` unregistered, RG-scoped). See "Audio archive — storage & lookup" |
| `detector/` | **Angels Envy** first pass (YAMNet head, 16 kHz, ~27 ms/burst) + **−50 dBFS RMS loudness floor before scoring** (= **Angels Envy Triple Oak**) + seconds-over gate | `audio_bursts` → `detection_candidates` | Python | ✅ **deployed REAL** (`detector:sidecar-v1`, TF 2.21; YAMNet baked offline; Redis-6.0 PEL reclaim). Kilo Lani selectable via `DETECTOR_PRIMARY_MODEL=kilo` (reads `audio_bursts_8k`). ✅ **Triple Oak (−50 dBFS RMS floor) LIVE** since 2026-06-13 (shipped at code defaults `rms_floor=-50`/`model_version=triple-oak`; verified killing quiet-room FPs) — `detector/loudness.py` + `DETECTOR_RMS_FLOOR_DBFS`; see Status |
| `validator/` | **GANON v6p "Phantom"** validation (v6 science: template match + RF TP/FP gate, HGB cascade selectable-but-unvalidated; confirms AE candidates); writes Cosmos | `detection_candidates` → `detections` + Cosmos | Python | ✅ **deployed REAL** (`validator:v6p-fused-v1`, rolled 2026-06-12 mid-500-sim, confirms verified live; GANON v6 science + re-ported fused chunk worker + STFT pad-trim — single candidates run **in-process, no pool**; byte-identical detections vs two-pool, label **`Phantom`** (site codeword; `VALIDATOR_GANON_V4_NAME=Phantom` set 2026-07-02, was `ganon-v6p`/`ganon-v6p-cascade`); `VALIDATOR_BACKEND=ganon-v4` env name unchanged; sklearn 1.8.0; `BATCH_COUNT=32` + Redis-6.0 PEL reclaim/sweep — see Status). Kilo + mock selectable |
| `tak_publisher/` | detections → CoT XML → sink | `detections` → drop/file/tak | Python | ✅ **deployed**, **sink=tak → `tak_receiver`** (2026-06-13) — sends CoT over internal TCP to the test receiver (`TAKPUB_TAK_HOST=drone-audio-tak-receiver`); heartbeat/PEL-redelivery/dedup retained. Set `tak_sink=drop` to log-only |
| `tak_receiver/` | **CoT test receiver**: asyncio TCP server, parses newline-delimited CoT from tak_publisher → Redis `cot_received` (shown in admin **TAK** tab). NOT a real TAK server (no relay/EUD mgmt) | TCP 8087 (internal) → Redis `cot_received` | Python | ✅ **deployed** (`tak-receiver:v1`, `tak_receiver.tf`, internal TCP ingress, min=max=1) — replaces the removed FreeTAKServer for transport testing |
| ~~`infra/terraform/fts.tf`~~ | **REMOVED 2026-06-13** — FreeTAKServer core + web UI deleted (apps, `fts.tf`, `fts_proxy/` nginx sidecar, `fts_*` vars, TF state). It was external + open (default admin/password, ephemeral state, broken status widget) and unused (no real TAK client ever connected). tak_publisher reverted to `drop`. | — | — | ❌ **deleted** |
| `admin/` | operator dashboard: Status (two latencies, sub-2 s in ms), **Detections** (browse, `_ts`-windowed), **Availability** (audio coverage Hot/Cool/Archive from `audio_catalog`), **Sensors** (audio liveness + SoH + Barrel Proof key stoplight; stray senders pruned), **Registered** (signing registry), **Pending Phones** (`/pending` — approve/reject enrollments), **Replay** (on-demand GANON over a station's archived audio), **TAK** (received CoT from `tak_receiver` — table + map, transport diagnostic), Users (Entra-only writes); **sites grouping (Patrick · Shaw · R&D)**; auth + site-RBAC | Cosmos (incl. `device_slots`/`device_keys` registry) + Redis (`sensors:soh`/`sensors:keystate`) + Blob | Python/FastAPI | ✅ **deployed** (HTTPS; Detections/Availability/TAK/Pending behind admin auth + site-RBAC; Replay bundles the GANON v6p pkg). **Registered tab → SIGNING REGISTRY (post-cutover):** `ADMIN_DEVICES_SOURCE=registry` — reads `device_slots`/`device_keys` + `sensors:soh` (the IoT-Hub-registry path `ADMIN_DEVICES_SOURCE=iothub` is **DEAD**; IoT Hub deleted). SoH (battery % · temp · charging ⚡ · wifi/cell RSSI) comes from the signed `/v1/soh` writes to `sensors:soh`, not twins. **NEW Pending Phones page (`/pending`):** lists White Dog (un-approved) enrollments → **approve** (bind `kid`→`device_id`) / **reject**; `otp_incident` rows are reject-only. **Sensors tab:** SoH from `sensors:soh` + a **key-validation stoplight** (verified / failed / unsigned) from `sensors:keystate`. (Historical: Registered once read the IoT Hub `registryRead` SAS via `ADMIN_IOTHUB_CONNECTION_STRING` with twin SoH + C2D commands; gone with the cutover.) |
| ~~`review/`~~ | **RETIRED 2026-06-13** — QST-analog operator UI was external + **unauthenticated** (open detection data + audio); deleted. Its **Detections + Availability** views moved into the authenticated `admin/`. Live spectrogram / Multi grid / signatures / time-window audio were NOT ported (removed with the app). Code in git history. | — | — | ❌ **deleted** (app, code, `review.tf`, CI matrix, TF state all removed) |
| `infra/terraform/` | all Azure IaC (one RG/state) | — | Terraform | ✅ **applied** |
| `.github/workflows/` | CI: build/push images to ACR + py compile | — | Actions | ✅ |

**Test-only vs production:** `simulator`, `webcam_bridge`, `gov_receiver` (a
temporary A/B harness), and `tak_receiver`
(+ the admin TAK tab, baked sim audio, the bootstrap
`jwehlen@gmail.com` admin, and mock model modes) are **TEST-ONLY — left behind
in a production run.** Test Container Apps are tagged **`tier = "test"`** and
count-gated on `*_enabled` flags. Authoritative list + production deploy
checklist: **`docs/TEST_COMPONENTS.md`** (`az resource list --tag tier=test`).

## Two planes (the core design split)

- **Management plane → SIGNED data-plane endpoints (IoT Hub DECOMMISSIONED
  2026-06-20).** The IoT-cutover replaced Azure IoT Hub entirely with the
  device-signed "Barrel Proof" HTTPS endpoints on `ingest`. Both hubs were deleted;
  `azurerm_iothub.main` was `terraform state rm`'d and `iothub.tf` tombstoned
  (`iothub.tf.decommissioned`). Management functions now map to:
  identity/keys → `device_keys`/`device_slots` Cosmos registry + phone `KeyRotator`
  (ES256 rotation via `/v1/enrollment/*`); **SoH** → signed `/v1/soh` → `sensors:soh`;
  **config + capture on/off** → Azure-signed `/v1/device-config` (`ConfigPoller`);
  **OTA descriptor + remote commands (wipe/reboot)** → the same `/v1/device-config`.
  The phone runs **IoT-free** (`AppConfig.iotEnabled` default false; `IotHubManager`
  gated off). `ingest` enforces signatures **per-origin**
  (`INGEST_ENFORCE_SIGNED_PREFIXES=GRANITE-` → phones must be signed; `ARGOS-SH*`
  Shaw feeders stay token-auth). Admin Registered tab reads the signing registry
  (`ADMIN_DEVICES_SOURCE=registry`). See the IoT-cutover Status entry. (Historical:
  IoT Hub carried device identity/DPS, SoH 60 s, C2D, twin desired/reported; it
  never carried audio — 256 KB cap + 4 KB metering made it wrong for ~100 KB bursts.)
- **Data plane → Redis Streams (memory-only).** `audio_bursts` is the hot path.
  TLS-only Azure Cache for Redis, **no persistence (no AOF/RDB)** — audio never
  lands on disk by design. Streams are length-trimmed (`MAXLEN`):
  `audio_bursts` is **2000** (reverted 2026-06-12 with the stress-test teardown;
  it was 6000 during the 500/1k tests). With the voice gate now a parallel
  consumer (not a relay), `audio_bursts` is trimmed by its **producers** —
  `INGEST_REDIS_MAXLEN` / `SIM_REDIS_MAXLEN` must agree because the lowest maxlen
  wins the trim (the old `AST_SINK_MAXLEN` / `audio_bursts_raw` stream is retired).
  The cache
  policy is `allkeys-lru`, so a full cache silently evicts whole keys — keep
  used_memory < 70% and `evicted_keys` at 0 (`scripts/redis_stream_check.py`
  checks both, plus per-group lag and trim-outran-delivery drops).

## Redis stream schemas (the contracts)

`audio_bursts` (one entry = one 5 s burst; written by ingest + simulator):
`device_id, session_id, seq, sample_rate, codec, duration_ms, captured_ms,
received_ms, lat, lon, site, origin, audio` — **`audio` is raw FLAC bytes** (no
base64, no JSON envelope; clients use `decode_responses=False`). **`received_ms`**
is stamped by ingest (SERVER clock) — paired with `confirmed_ms` it gives a
skew-free in-cloud latency; `captured_ms` is the DEVICE clock. (`is_voice`/
`voice_score` are **no longer stream fields** — the voice gate is a parallel
consumer that writes them to the `voice:<msg_id>` side-channel keyed by the
audio_bursts entry id; only the archiver reads them, at flush.)

`audio_bursts_8k`: same + `source_rate`. `detection_candidates`: burst fields +
`ae_drone_score/ae_peak/ae_seconds_over/ae_over_count` + `audio`.
`detections` (lightweight, no audio): `detection_id, device_id, captured_ms,
received_ms, site, lat, lon, model_name, model_version, ae_*, validator,
ganon_correlation, confirmed, confirmed_ms`. (`ganon_correlation`/`ganon_detail`
are **legacy field names** kept for schema compat — they carry the active
validator's score; admin/review read `kilo_correlation` OR `ganon_correlation`.)
Admin shows two latencies to `confirmed_ms`: **Sensor→Detect** (`captured_ms`,
device clock, skew-clamped) and **Data→Detect** (`received_ms`, skew-free in-cloud).

## Adding an audio feeder (the generic pattern)

Any audio source — a phone, an SDR, a pull API, a public webcam, a file replay —
becomes a sensor by doing exactly one thing: **POST 5-second FLAC bursts to the
`ingest` HTTP endpoint** with the burst headers. ingest XADDs to
`audio_bursts`, and from there the burst is indistinguishable from a phone's:
`audio_bursts` → resampler/archiver/detector (+ the parallel voice gate) →
validator → TAK + Cosmos. You write *only* the source→bursts adapter; the whole
cascade is reused.
Two reference feeders to copy: **`shaw_bridge/`** (pull API: QST windows) and
**`webcam_bridge/`** (live stream: yt-dlp→ffmpeg). For a **phone fleet** the
pattern is instead a **middle-man relay** in the phones' own cloud — reference
impl **`gateway/`** (FastAPI, async-accept + warm keep-alive pool to `ingest`,
deploy-anywhere; **not in this repo's TF/CI**). It speaks the same `/v1/bursts`
contract, holds the single `PREFIX-*` pipeline token (phones keep their own
revocable inbound tokens), and runs on a 0.25–0.5 vCPU / 256–512 MB container.
See `gateway/README.md` (config + sizing + latency). **Live UAT instance
(2026-06-19):** deployed to **ArgosUAT GCP** (Cloud Run `burst-gateway`,
us-central1, `https://burst-gateway-895207822840.us-central1.run.app`) **funneling
GRANITE-003** — its twin `ingest_url` points at the Cloud Run URL with a per-device
**inbound** token; the gateway holds the **`GRANITE-*` upstream** token (added to
ingest's allowlist alongside the kept per-device tokens) and forwards to Azure
ingest. Verified: gateway `/metrics` forwarded==received, `rejected_upstream==0`.
Tokens live in Cloud Run env (UAT; Secret Manager for prod). GRANITE-003's
per-device direct token is kept as a revert path (twin `ingest_url` → Azure ingest).
Steps for a producing feeder:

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
   `Authorization: Bearer <token>` — **REQUIRED now** (per-device auth is live, see
   Status). Your feeder needs a token whose ingest-side owner is either your exact
   `x-device-id` (per-device, like a phone) or a `PREFIX-*` covering all your
   `x-device-id`s (gateway, like the Shaw bridge's `ARGOS-SHAW-*`). Reuse
   `webcam_bridge/.../ingest_client.py` verbatim (it sends the bearer when
   `INGEST_TOKEN` is set). A 2xx = XADDed; 401 = bad/no token; 403 = token valid
   but not for that `x-device-id`.

3. **Pick an `origin` tag** for the fleet (`device`/`sim`/`argos`/`webcam`
   exist). Non-`sim` origins get the prod 30-day Cosmos TTL; use `sim` if you
   want detections to self-expire in ~1 h.

4. **Register the sensor in the signing registry** (management-plane visibility —
   identity, keys, SoH). **There is no IoT Hub** (decommissioned 2026-06-20): a
   phone-class device enrolls via `/v1/enrollment/*` (Knox OTP → auto-accept, or
   field/no-OTP → admin **Pending Phones** approval) and lands in the Cosmos
   `device_slots`/`device_keys` registry; a token feeder just needs its `INGEST_AUTH_TOKENS`
   owner entry. The data path flows on the bearer token alone; registry membership
   is what makes the device show in admin/Registered and report SoH (signed `/v1/soh`).
   (`scripts/register_sensors.py`'s old `az iot hub device-identity create` path is
   historical — no IoT Hub to register against.)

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

- **Two-stage cascade = AE detector → Ganon validator.** Stage 1 **Angels Envy**
  (YAMNet head, ~27 ms/burst) is the cheap high-recall gate on every burst; the
  gate fires a candidate, and stage 2 **GANON v4** confirms on the candidate
  audio. Ganon is a **genuinely independent modality** (spectrogram template match
  + a RandomForest TP/FP gate) vs the YAMNet detector — real agreement, not a
  correlated CNN-on-CNN re-vote. On phone-mic clips it separates cleanly (drone
  `corr≈0.70` vs ambient/webcam `0.000`).
- **The validator IS the standalone GANON v4 service.** Stage 2 lives in its own
  repo (`jwehlen-cell/ganon-v4`) and deploys as its own Redis-consuming Container
  App: consumes `detection_candidates`, runs GANON v4 (8 kHz/float32 matcher,
  `GANON_MATCH_DTYPE=float64` to reproduce original numerics; RandomForest TP/FP
  gate), emits confirmed `detections` + Cosmos. **Kilo Lani** (the Argos
  spectrogram CNN) is the **selectable alternate *detector*** (own repo
  `kilo-lani`), NOT the production validator — as a validator it's a *more
  correlated* CNN-on-CNN second opinion and false-fired on phone ambient (scored
  0.49-0.94) where Ganon cleanly rejects. The leftover `validator/` Python service
  (Kilo + mock) is a fallback, superseded by the ganon-v4 service.
- **Separable components live in their own private repos (de-vendor + pull).**
  Each proprietary/reusable piece is its own `jwehlen-cell` repo, not vendored in
  this monorepo: **`ganon-v4`** (template matcher → standalone Redis service),
  **`kilo-lani`** (the Kilo model `.keras` + self-contained `kilo_lani.py`; a
  model/library used by BOTH detector and validator), **`qst-client`** (the QST
  Keycloak/audio client; a library used by `shaw_bridge`). All three are
  **private** (Ganon/QST are third-party/ENSCO; Kilo is the proprietary Argos
  model). The build **pulls** these onto disk rather than bundling them in git.
  **Status (2026-06-10): DE-VENDORED.** This repo is now the **model-agnostic
  pipeline** (cascade + simulator + infra) — it tests the whole pipeline
  regardless of which model is loaded, so it's safe to keep/publish privately.
  The model-specific files are **gitignored** and staged onto disk at build
  (Docker `COPY` reads disk; .gitignore only stops git tracking — so builds here
  still work, but a **fresh clone must run `scripts/stage_components.sh`** to
  pull them). De-vendored paths (see `.gitignore`): `validator/ganon_v4_pkg/` +
  `validator/src/validator/ganon_v4.py` (←ganon-v4); `detector/.../models/kilo.py`,
  `validator/.../kilo_validator.py`, `detector/kilo_selftest.py` (←kilo-lani);
  `shaw_bridge/.../qst.py`, `review/seed/refresh_from_qst.py`,
  `review/seed/qst_signatures_raw.json` (←qst-client; signatures are operational
  data, regenerated not vendored). The pipeline-side adapters were copied into
  each component repo's `pipeline/` dir (the staging source). All model imports
  are **lazy** (validator `build_validator`, detector `angels_envy`→`.kilo`) so
  the de-vendored repo still imports/runs in mock mode.
- **Kilo validator is decoupled** (CPU-heavy/slow vs AE): separate service,
  bounded per-replica concurrency, KEDA-scales out on `detection_candidates`
  backlog — AE throughput is never coupled to Kilo latency. Kilo wants **clean
  8 kHz**: it **anti-alias downsamples** the 16 kHz candidate with scipy
  `resample_poly` (naive linear interp aliases and tanks a real drone to ~0).
  **Live numerics (≠ the native 0.35): `VALIDATOR_KILO_NORM=per_clip_mean`,
  `METHOD=mean`, `THRESHOLD=0.55`.** Fixed `mu=-14` was Argos-sensor calibrated
  and scored ~0 on the hotter live/phone audio, so we center each clip on its own
  log-power mean. `method=max` over-fired (lone ambient windows hit ~0.94);
  `mean` + 0.55 rejects phone ambient (mean tops ~0.49) and a sustained drone
  clears it. Tune live via `containerapp update --set-env-vars` — **the prefix is
  `VALIDATOR_KILO_*`; bare `KILO_*` is silently ignored** (config reads the
  `VALIDATOR_` namespace). Terraform `workers.tf` + `config.py` defaults pin these.
- **Why AE first / Kilo second:** AE (26.8 ms/burst) benchmarked ~30% cheaper than
  Kilo (38.3 ms) — both ~0.05–0.08 vCPU-s/burst, far below the old cost-model
  guess. Running cheap AE on every burst and the pricier Kilo only on candidates
  is the cheaper ordering. **Primary detector = `angels-envy`**
  (`DETECTOR_PRIMARY_MODEL`); it reads `audio_bursts` (16 kHz native for YAMNet).
  **YAMNet is baked into the image** at build (no tfhub.dev egress at runtime;
  `DETECTOR_YAMNET_PATH`) + needs `tf-keras` under TF 2.21. Kilo Lani stays baked
  + selectable as the detector (`DETECTOR_PRIMARY_MODEL=kilo`, reads
  `audio_bursts_8k`); `detector/kilo_selftest.py` still gates the build
  (drone clip 0.85061).
- **Storage:** audio is memory-only by default. The `archiver` optionally keeps
  hourly FLAC in Blob with a tiered lifecycle — `sim/` → Cold then **delete at
  ~48h** (cost proof, no spend); `prod/` → Hot→Cool(1d)→Archive(30d). Hourly
  batching (not per-burst blobs) keeps transaction cost negligible. Lookups are
  served by a Cosmos **audio catalog** + blob index tags, never by walking the
  store or rehydrating Archive — see **Audio archive — storage & lookup** below.
- **Detections store:** mirrored to **Cosmos DB serverless with native,
  per-origin TTL** — Firestore parity, for the admin's recent-detections view.
  **Real-device detections kept 1 year (`cosmos_prod_ttl_seconds`=31536000);
  simulator (`origin=sim`) detections expire fast (1h)** so test runs don't
  accumulate. The validator sets a per-doc TTL by origin; the container default
  is the 1-year prod value. Best-effort write; never blocks the alert.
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
- **Catalog `tier` field**, kept exact by the **`tier_sync`** reconciler (see
  below). The stored field drifts on its own — it's set at write time, so live
  segments written Hot still read `Hot` after the lifecycle ages them; backfill
  segments written straight to Archive stay correct.
- **Native** `Find Blobs by Tags` / `List Blobs` — no rehydration, but O(n);
  the rebuild/audit path, not the hot path.

**`tier_sync` (catalog tier accuracy) — BUILT, NOT YET DEPLOYED (evaluate next).**
Keeps the catalog `tier` matching the real blob tier after lifecycle moves
(Hot→Cool→Archive) or manual re-tiers. `tier_sync/` reads each segment's actual
tier (a metadata read — no rehydration) and patches drifted docs; deployed as a
small always-on Container App reconciling hourly (`tier_sync.tf`, 0.25 vCPU,
`TIERSYNC_RECONCILE_INTERVAL`). **Why polling, not events:** the cleaner design
is Event Grid `Microsoft.Storage.BlobTierChanged` → queue → patch, but
**`Microsoft.EventGrid` is NotRegistered on the MCHMR subscription and the
RG-scoped account (`joe@mchmr.us`) can't register a provider** (`register/action`
denied at subscription scope). Decision for tomorrow: (a) ship the hourly
reconciler as-is (works under RG-scope, accurate within the day; needs the image
built + `terraform apply` + roll), or (b) have a subscription admin register
`Microsoft.EventGrid` and switch to the real-time event path. Until either ships,
**age-derivation is the source of truth** for tier; the stored `tier` field is
write-time-only and can read stale for live (non-backfill) segments.

**Key fact:** in Azure, blob **metadata/properties/tags are readable on
Archive-tier blobs with no rehydration** — only downloading the FLAC *content*
triggers rehydration (hours + per-GB fee). So every "what / where / which tier"
question is a cheap transaction op or a Cosmos query; Archive retrieval is only
ever paid when you deliberately pull audio back for re-processing.

## Conventions

- **Model names:** every model gets a cool name. Voice gate = **Silero VAD**.
  First-pass detector = **Angels Envy (AE)** (YAMNet head; deployed) — the build
  with the −50 dBFS pre-scoring RMS loudness floor is **Angels Envy Triple Oak**
  (`model_version=triple-oak`; floor-less predecessor was `clean`). **Kilo Lani**
  (spectrogram CNN) is now the **validator** (and the selectable alternate
  detector) — its model + inference are the **`jwehlen-cell/kilo-lani`** repo.
  **GANON v4** (independent-modality template matcher + TP/FP gate) is the
  **validator** (stage 2), running as its own standalone Redis service from
  **`jwehlen-cell/ganon-v4`**. The **QST** client lives in **`jwehlen-cell/qst-client`**.
- **`origin` tag** on every burst (no IoT twin anymore — IoT Hub gone; for phones
  ingest stamps site+origin server-side from the device id, see Gen 3.20): `device`
  (phones), `sim` (simulator), `argos` (Shaw bridge), `webcam` (public-webcam bridge
  — now set to `sim` via `WEBCAM_ORIGIN=sim`, treated as R&D test gear),
  `gov-noarchive` (gov_receiver RDS path). Simulator/sim data is tagged `sim`
  end-to-end (stream field, `sim/` blob prefix, short Cosmos TTL) for the cheap
  self-deleting lifecycle; other (non-skip) origins get the prod TTL.
- **Sites (admin only).** The raw `site` field is a per-device label, so the GCP
  "sites" grouping is recreated at read time in the admin (`admin/site.py`):
  SH/Shaw→`Shaw`, Patrick phones→`Patrick`, webcam/sim→`R&D`. Covers historical +
  live with no producer/twin change; review/QST left on "all". The Sensors page
  also prunes stray one-off test senders (offline + < `STRAY_PRUNE_MIN_BURSTS`).
- **Admin auth + site RBAC** (`admin/auth/`, full runbook `docs/AUTH.md`). Two
  login paths → one identity: **Entra** Easy Auth (`X-MS-CLIENT-PRINCIPAL-NAME`)
  for org users, and **local** username/password (Argon2id + signed session
  cookie) for SCIF operators who can't do Entra MFA. The **`users` Cosmos
  container** (one doc/email) is both credential vault (local users have a hash;
  Entra users don't) and authorization map (`role` admin/viewer + `allowed_sites`,
  `["*"]`=all). Default-deny; cookie carries identity only (role/sites re-read each
  request so disable is instant). `filter_by_site` filters every site-bearing view
  (admins bypass). **Authorization model (admin:entra-usermgmt-v1, 2026-06-13):**
  the `admin` **role grants every PAGE** (incl. viewing `/users`); but the
  **user-store WRITES** (`/users/upsert`, `/users/{email}/password`,
  `/users/{email}/delete`) additionally require the caller's `source == "entra"`
  — a local username/password admin can VIEW `/users` but not add/edit/delete
  accounts (the `require(..., entra=True)` gate; `users.html` hides the controls,
  shows "view only"). So **only Entra (SSO) users can write the `users` container
  via the UI**; local/CLI bootstrap (`seed_admin` or a direct Argon2id doc write)
  is the only way to provision accounts until **Easy Auth is configured** (it is
  NOT yet — so UI user-management is effectively disabled for everyone right now;
  see the Easy Auth note below). Admin **Users** page + `python -m admin.seed_admin`
  CLI manage accounts; the CLI bootstraps the first admin using a **time-bound** Entra token
  (`DefaultAzureCredential`, ~1h) — no standing data keys (the only app secret is
  `ADMIN_SESSION_SECRET`, a TF `random_password`). Single-factor compensations:
  ≥14-char policy + forced first-login change, Redis login lockout (5/15 min),
  `SameSite=Strict` secure cookie, `audit` container (1-yr TTL), and an optional
  ingress IP allowlist (`admin_allowed_cidrs`, SCIF egress). **Rollout order:
  deploy image → seed admin → set `admin_require_auth=true`** (flipping first only
  fails safe — UI denies all, CLI still works). **LIVE 2026-06-13: `ADMIN_REQUIRE_AUTH`
  flipped to `true` out-of-band** on `drone-audio-admin` — the site now requires
  login (verified: `/` → 303 `/login`; bad pw → 401). First local user
  `jwehlen@gmail.com` (role admin, sites `['*']`) seeded with a temp password +
  `must_change_pw` (forced reset on first login). The TF var still **defaults
  false**, so a full/targeted `terraform apply` on admin would REVERT auth to open
  — land `admin_require_auth=true` in `admin.tf` before any such apply, or keep it
  out-of-band. (Initial pw was set by writing the Argon2id hash directly into the
  `users` doc — same method as the qst recovery — since `seed_admin` needs a TTY
  exec.)
- **Admin Replay tab** (`admin/replay.py`, `templates/replay.html`). "Call GANON
  on demand": pick a **station + UTC window + model**, and the admin runs the
  staged `ganon_v4_pkg/ganon_replay.py` as a **background subprocess** that pulls
  that device's hourly FLACs (catalog via managed identity, blob via the
  `blob-connection-string` secret wired from the storage-account resource — no
  key in app code), decodes to 8 kHz, runs GANON, and **streams** decisions
  (`decisions.jsonl`: corr / prob_tp / freq band / chunk) back to the tab as
  they're found. **Model dropdown:** **Phantom — GANON v6p (production · RF
  gate)** is the default (backend key `randomforest`, `drone_8.2WAV.json`
  config); the **v6 cascade** is offered second + flagged heavier. The start time
  is a **`datetime-local` picker pre-filled to the previous full UTC hour**
  (`server.py` computes `default_start`, `replay_run` appends `Z` for
  `ganon_replay.py`). **AE Triple Oak replay is deliberately NOT offered** — the
  detector runs YAMNet/TF and the admin image carries only the GANON/sklearn
  stack; bundling TF (~1GB + cold-start hit) was deferred (decided 2026-06-13).
  GANON is **bundled into the admin image** (`admin/ganon_v4_pkg/`, gitignored —
  staged like the validator; + sklearn 1.8.0/scipy/scikit-image/soundfile,
  libgomp1). **GANON detect() runs over a WHOLE hour**, so a run is a
  multi-minute, memory-heavy batch — hence admin bumped to **cpu 2 / 4 GiB**
  (cascade OOM-killed at 2 GiB) and **`max=1`** (jobs tracked in-memory, so every
  poll must hit the same replica; min stays 0). Site-RBAC applies (the station
  list + run/status are filtered to the caller's sites). Toggle:
  `ADMIN_REPLAY_ENABLED` / TF `admin_replay_enabled`. Deployed
  `admin:replay-time-v1` (prev-hour picker + Phantom default; bundles GANON
  **v6p**: fused chunk worker + pad-trim make whole-blob replay ~5× faster and
  ~40 % lighter on RAM; the 2/4Gi sizing keeps headroom for the cascade backend).
- **Phone capture.** Mic opened **UNPROCESSED** (raw — no Samsung AGC/NS that
  ducked level + made a drone read as voice), fallback to MIC. **`TimeSync`**
  corrects `captured_ms` on a WiFi-only fleet: WiFi-only phones get no cellular
  NITZ so the RTC drifts seconds; an hourly SNTP query (WiFi only; on cellular
  trust the system clock) provides a monotonic-based corrected `nowMs()`.
  **TLS-only audio (Gen 3.17):** the data plane is HTTPS — ingest ingress is
  `allowInsecure=false` (TLS terminated at the Container Apps edge) and the phone
  uses OkHttp with standard cert validation. Hardened so the *device* enforces it
  too: manifest `usesCleartextTraffic="false"` + `AudioUploader` refuses a
  non-`https` `ingestUrl` (so a mis-provisioned `http://` URL can't leak the first
  request — audio + bearer token — before any server redirect). **Current OTA:
  Gen 3.17 (`versionCode 17`) — built + DEPLOYED 2026-06-19.** Debug-signed and
  verified the signer cert matches the installed Gen 3.15 (same key ⇒ the update
  installs); `app-3.17.apk` uploaded to the `apks` blob, `desired.ota` twin set on
  PHONE-PATRICK-003/004 (versionCode 17 + 90-day read SAS + sha256). PATRICK-004
  (online) is pulling it; PATRICK-003 has been offline since 06-15 and applies on
  reconnect. (Bumped 16→17 because the first push used a malformed `az
  --full-uri` SAS — `%2F`-encoded path, 400 — and PATRICK-004 attempted 16, failed
  the download, after which the OtaUpdater anti-loop guard skips a re-pushed 16; a
  version bump is the designed recovery. **Build SAS by appending the token to a
  hand-built `…/apks/app-X.apk?` URL — never `--full-uri`.**) Install is silent
  on a Device-Owner phone, else operator-confirmed.
- **Remote self-recovery (Gen 3.18) — built + DEPLOYED 2026-06-19.** The fleet
  is unattended for **months** and must self-heal after an unexpected outage
  (solar panel snows over → wind clears it → cold boot, no human).
  **RECOVERY ANCHOR (post-cutover 2026-06-20):** the durable anchor is now the
  device's **signing key + the Cosmos registry** — NOT the IoT Hub identity (deleted).
  A dark device wakes → `ConfigPoller` pulls the signed `/v1/device-config` (current
  `ingest_url`/capture state/etc.) and `KeyRotator` rotates its key via
  `/v1/enrollment/*` if expiry is near — **no IoT re-auth**. Re-enrolling with a fresh
  OTP regenerates the key, so the anchor is recoverable even if the key is lost.
  (Historical Gen 3.18 mechanics, now superseded: the device re-authed to IoT Hub
  with its durable identity key and read twin `desired.config.ingest_token`/`ingest_url`;
  `handleDesired` snake-case fix; `ingestTokenRev` reported to twin. All twin/IoT
  plumbing is gone — config now arrives via the signed endpoint.) Runbook:
  [docs/SENSOR_SECURITY_RUNBOOK.md](docs/SENSOR_SECURITY_RUNBOOK.md) → *Remote recovery*.
  **Deploy status:** debug-signed APK (signer `f2611c1e…`, matches the installed
  build ⇒ OTAs cleanly) uploaded to the now-private `apks` blob; `desired.ota`
  set on PHONE-PATRICK-003/004 via `ota_push.py` (7-day SAS). `twin_refresh.py`
  dry-run confirmed both twins' `ingest_token` already in sync with the live
  allowlist (per-device tokens) and the OTA SAS fresh — recovery payload valid.
- **OTA kiosk self-heal (Gen 3.19) — fixes a live regression, DEPLOYED 2026-06-19.**
  The Gen 3.18 OTA **dropped both phones out of kiosk** and needed manual
  recovery. Root cause: a `PackageInstaller` self-update kills the process and
  tears down the lock-task (kiosk), the OS sends `ACTION_MY_PACKAGE_REPLACED` to
  the new app — but **nothing handled it**, so `MainActivity` never relaunched
  and `enterLockTask()` never re-ran (`BootReceiver` only restarts the *service*,
  not the kiosk Activity). Pre-existing OTA-path gap, exposed by the 3.18 push.
  **Fix:** new `PackageReplacedReceiver` (manifest `MY_PACKAGE_REPLACED`,
  `exported=false`) re-asserts `KioskController.applyKioskPolicies()`, restarts
  `AudioCaptureService`, and relaunches `MainActivity` (NEW_TASK → onResume
  re-enters lock task). Device-Owner/persistent-HOME app is exempt from
  background-activity-launch limits, so it foregrounds with no human.
  **One-time caveat:** the receiver must already be installed to catch the NEXT
  replacement, so the Gen 3.18→3.19 OTA itself **still drops kiosk once** (3.18
  has no receiver) — that rollout needs one final manual kiosk recovery. **Every
  OTA from Gen 3.19 onward self-heals kiosk with no touch.** Deployed: debug-signed
  `app-3.19.apk` (sha256 `22e69d9f…`), `desired.ota` versionCode 19 set on both
  phones (7-day SAS). Confirmed: both reconnected, applied 19, **kiosk self-healed**.
- **Identity obfuscation (Gen 3.20) — built + DEPLOYED 2026-06-19.** Reduce what a
  captured/inspected phone (and its kiosk screen) reveals. **(a)** Kiosk screen no
  longer shows the ingest endpoint URI (the hostname is telling — mission/Azure-Gov);
  only the device name remains. **(b)** Phone no longer sends `x-site`/`x-origin`
  headers nor reports site/origin to the IoT twin — **site + origin are SERVER
  info now**, stamped by ingest from the device id (`INGEST_DEVICE_MAP`). **(c)**
  **Codeword device id:** the DATA-plane id (x-device-id + kiosk display + Cosmos
  detections + ingest allowlist owner) is now an opaque **site codeword —
  `GRANITE` = Patrick** (PHONE-PATRICK-003→**GRANITE-003**, -004→**GRANITE-004**).
  (Historical: at the time of Gen 3.20 the IoT Hub identity kept its own name
  `PHONE-PATRICK-003/004` as the management/recovery anchor; that anchor — and IoT
  Hub itself — is **GONE post-cutover**. The device is now fully GRANITE end-to-end
  and the anchor is the signing key + Cosmos registry.) Set via twin
  `desired.config.device_id` (handleDesired applied it live — `DeviceIdentity` is no
  longer memoized); the live equivalent is the signed `/v1/device-config` `device_id`. **Rollout (verified):** OTA 3.20 → both phones on vc20; ingest
  rolled `ingest:codeword-v1` + `INGEST_DEVICE_MAP` env (GRANITE-003/004 + the old
  PHONE-PATRICK ids → Patrick/device, for a lossless transition); allowlist owners
  re-labeled PHONE-PATRICK-003/004→GRANITE-003/004 (token VALUES unchanged); twin
  `device_id` pushed; admin rolled `admin:codeword-v1` (`GRANITE`→Patrick grouping,
  belt-and-suspenders — ingest already stamps `site=Patrick`). Both phones report
  `configAppliedMs` + matching `ingestTokenRev` ⇒ codeword applied, tokens intact.
  **Out-of-band drift:** `INGEST_DEVICE_MAP` is set as env (like `INGEST_AUTH_TOKENS`)
  — a full ingest TF apply would strip it; land both in `ingest.tf` before any such
  apply, or keep targeted. (Data-plane audio-flow as GRANITE-* not directly verified
  here — prod Redis read is gated; confirm via the admin Sensors page.)
  **SoH-join fix (`admin:codeword-soh-v1`, same day):** the identity split broke the
  Sensors-page SoH join — sensors list by the codeword (heartbeat) but SoH comes from
  IoT twins keyed by the IoT identity, so the keys missed and SoH vanished. Fix:
  **`ADMIN_DEVICE_ALIAS`** env (JSON `{iot_identity: codeword}`) — the admin displays
  IoT-twin rows under the codeword (Registered shows GRANITE-003 WITH its SoH) and
  reverse-maps codeword→IoT identity for lifecycle actions. `admin/config.py`
  (`device_alias`/`device_alias_reverse`) + `repos/devices.py`. Out-of-band env (not
  in `admin.tf`) — same drift caveat.
  **IoT-identity rename — BOTH PHONES DONE on-cable (2026-06-19). No PATRICK
  identities remain.** *(HISTORICAL: this whole IoT-identity-rename runbook predates
  the 2026-06-20 IoT-Hub decommission — there are no IoT identities at all anymore.
  Kept as the device-rename procedure of record; the `az iot hub`/twin steps are no
  longer applicable.)* Final state: IoT identities = `GRANITE-003` + `GRANITE-004`
  (both Connected); `ADMIN_DEVICE_ALIAS` **removed** (identity==codeword, no alias
  needed); `INGEST_DEVICE_MAP` trimmed to `{GRANITE-003, GRANITE-004}`; allowlist
  owners + per-device OTA blobs + twins all GRANITE. The phones are fully GRANITE
  end-to-end; only the **site grouping stays "Patrick"** (server-side, by design).
  The IoT Hub device identity was the last PATRICK reference (the management/recovery
  anchor). Azure can't rename in place — it's create-new + delete-old + re-key the
  device — and a *remote* re-key is a chicken-and-egg brick risk (the phone reads the
  new connection string over the very connection being replaced), so it was a
  physical-visit op done on each phone while cabled. **Method (kept as the runbook
  for any future site rename):**
    1. `az iot hub device-identity create -d GRANITE-004` (+ mirror twin tags
       `origin`/`fleet`); grab its connection string.
    2. Build the **debug** APK with GRANITE-004 provisioning baked
       (`gradlew assembleDebug -PdeviceId=GRANITE-004 -PiotHubConnectionString=… -PingestToken=… -PingestUrl=…`).
    3. `adb install -r -d` (Device Owner is non-test, so uninstall/`pm clear` are
       blocked — reinstall keeps DO + data, same debug key).
    4. `adb shell run-as com.dronesensor.app rm …/shared_prefs/drone_sensor_config_secure.xml`
       (debuggable build ⇒ run-as works) → resets `buildProvisioned`.
    5. **`adb reboot`** (NOT `am force-stop` — the kiosk resists it; only a reboot
       gives a clean process so `DroneSensorApplication` re-provisions from the
       baked GRANITE BuildConfig). On boot the empty prefs fall back to the baked
       GRANITE conn string and it connects under the new identity.
    6. Verify GRANITE `connectionState=Connected` + provisioning log; then
       `az iot hub device-identity delete -d PHONE-PATRICK-00X`, `revoke-ota
       PHONE-PATRICK-00X` (orphan blob), set the GRANITE twin recovery payload
       (`ota_push push … GRANITE-00X` + desired.config ingest_token/url), and
       remove the device's `ADMIN_DEVICE_ALIAS` entry.
  **Live state (both phones converted):** identities = `GRANITE-003` + `GRANITE-004`
  (both Connected, vc20, uploading; kiosk + Device Owner intact). `ADMIN_DEVICE_ALIAS`
  **removed** entirely (identity==codeword now); `INGEST_DEVICE_MAP` =
  `{GRANITE-003, GRANITE-004}`; allowlist owners + per-device OTA blobs + twins all
  GRANITE. No PATRICK identity remains.
- **Field WiFi recovery + production Start/Stop (Gen 3.22) — OTA'd 2026-06-19.**
  Two field-hardening fixes. **(1) WiFi recovery:** a WiFi-only phone whose known AP
  vanished used to reboot-loop (`ConnectivityWatchdog` rebooted at 5 min, but a
  reboot can't fix a gone AP, and the kiosk only showed the status screen so an
  on-site operator couldn't add a network). Now: after `wifiRecoveryTimeoutMs`
  (3 min) of **no usable network**, the watchdog sets `ServiceStatus.recoveryActive`
  and **does NOT reboot** (reboot is reserved for network-present-but-no-cloud
  hangs); `MainActivity` surfaces the **WiFi picker inside lock-task** ("Connection
  lost — select a Wi-Fi") so an operator joins a new SSID **without leaving kiosk**
  (no settings access, no security bypass). Auto-reverts to status when a network
  returns. **(2) Start/Stop:** on a **Device Owner** (production kiosk) the on-device
  Start/Stop buttons are **hidden** — capture is cloud-only (was IoT Hub C2D
  set-state; **post-cutover it is the signed `/v1/device-config` capture flag** via
  `ConfigPoller`); buttons remain for dev/installer (non-DO) builds.
  Shipped debug-signed `app-3.22.apk` (vc22 — bumped past the vc21 burned on
  GRANITE-004 by the expired-SAS test), per-device OTA to GRANITE-003/004 (3.20's
  receiver self-heals kiosk on install).
- **Cert-pin vs gateway-CA fix (Gen 3.23) — OTA'd 2026-06-19.** Funneling
  GRANITE-003 through the **GCP gateway** stuck it in "reconnecting": `AudioUploader`
  **certificate-pins the DigiCert CA** that signs Azure ingest, but Cloud Run
  presents **Google Trust Services** — so once a fresh process posted first to the
  `*.run.app` gateway host, the DigiCert pin rejected every upload. (It silently
  "worked" pre-3.22 only because the client was cached pinned to the *Azure* host,
  leaving the gateway host unpinned.) **Fix:** pin DigiCert **only for
  `*.azurecontainerapps.us`** hosts; use standard system-trust TLS for any other
  host (a gateway) — still encrypted + cert-validated, and the gateway→ingest leg
  is separately TLS-validated. The client is now **cached per-host** (a twin
  ingest-URL repoint rebuilds it with the right policy). Recovery: GRANITE-003 was
  reverted to direct Azure to unstick it, then OTA'd to 3.23 and **re-funneled
  through the gateway — verified** (gateway `/metrics` forwarded climbing,
  `rejected_upstream=0`). Tradeoff: the phone→gateway leg is system-trust (not
  pinned); pinning a specific gateway's CA (e.g. GTS for Cloud Run) is an optional
  future hardening. GRANITE-004 stays direct Azure (gets 3.23 on next check-in).
- **WiFi recovery JOIN was broken on Android 9 — fixed (Gen 3.24) 2026-06-19.**
  Critical finding while prepping a field WiFi-recovery test: `WifiSetupHelper.suggest()`
  used **`WifiNetworkSuggestion` (API 29 / Android 10+)** and hard-errored below
  that — but the **S8 fleet runs Android 9 (API 28)**. So the recovery picker
  showed + scanned, but **tapping a network to JOIN failed** ("requires Android
  10+") — the recovery feature couldn't actually reconnect a phone on the real
  hardware (the field-stuck case, unfixed). (It's also why the phone never
  app-joined its AP — WiFi was added manually in Settings pre-kiosk.) **Fix:** a
  **legacy `WifiConfiguration` add/enable path for API < 29** (`joinLegacy` — these
  are Device Owner phones, so add/enable/radio-toggle work): ensures the radio is
  on, replaces any prior config for the SSID, `addNetwork` + `enableNetwork(…,
  disableOthers=true)` + `reconnect`. API 29+ keeps the suggestion path. Shipped
  Gen 3.24 (`adb install` to the cabled GRANITE-004 + per-device OTA to both).
  **NOTE for the fleet: every S8 (Android 9) needs Gen 3.24+ or its WiFi recovery
  can't reconnect.**
- **Phone security hardening (from the red-team review).** Implemented in code +
  build-verified, but **NOT yet on the live phones** (see deploy caveat):
  - **Secrets at rest:** `AppConfig` now uses Keystore-backed
    **`EncryptedSharedPreferences`** (was plaintext XML a debuggable/rooted device
    could read via `run-as`); first run migrates the legacy plaintext store in and
    wipes it.
  - **MitM:** the audio uplink **certificate-pins** the DigiCert **intermediate +
    root** that sign Azure Container Apps certs (`AudioUploader.client()`) —
    pinning the CA, not the rotating leaf, survives cert rotation while defeating a
    rogue trusted-CA MitM. **If Azure changes CA, update the pins or uploads fail
    closed.** (TLS itself was already enforced: ingress `allowInsecure=false` +
    `usesCleartextTraffic=false` + https-only `ingestUrl` guard.)
  - **Build posture:** the `release` buildType is now **non-debuggable + R8
    obfuscate/shrink (`isMinifyEnabled`/`isShrinkResources`) + real release
    signing** (`signingConfigs.release` from a **gitignored** `phone/keystore.properties`
    + `phone/keystore/release.jks` — **BACK THESE UP out-of-band; losing the
    keystore = can't sign future updates**). Keep rules in `proguard-rules.pro`
    (Azure IoT SDK + Tink are reflection-heavy). Release APK verified
    non-debuggable, obfuscated (`La/a;`), 5.2 MB.
  - **DEPLOY CAVEAT:** the release key ≠ the debug key the phones run, so a release
    build **cannot OTA over the debug-signed** install (Android rejects the
    signature change) — it ships by **fresh reinstall**. And R8 needs **on-device
    validation** before production (the Azure IoT MQTT/Tink reflective paths only
    fail at runtime). Until reinstalled, PATRICK-003/004 stay on the debug-signed,
    debuggable Gen 3.19.
  - **On-disk + obfuscation audit (2026-06-19) — verified, DECISION: HOLD.**
    Audited the live (OTA-shipped) build vs release: **(a) secrets encrypted at
    rest** — ingest token / IoT conn string / DPS key in `EncryptedSharedPreferences`
    (AES256), signing key in hardware Keystore/StrongBox; the only plaintext item
    is the **non-secret `device_id`** (in every burst header anyway — intentionally
    left plaintext; encrypting it risks orphaning device identity for no gain).
    **(b) minimal disk** — the entire write surface is the encrypted config store,
    the plaintext device_id, and a transient OTA APK in `filesDir/ota`; **no audio,
    no DB, no external storage** (audio is memory-only → HTTPS). **(c) obfuscation**
    — the **debug** build (current OTA) is `debuggable=true` + fully un-obfuscated
    (all 45 app classes in clear text); the **release** build is non-debuggable +
    R8-obfuscated (7 manifest-entry-point classes kept, 238 renamed). Obfuscation
    therefore exists **only in the release build, which can't OTA** (key change).
    **Decision: HOLD** — not worth a physical reinstall yet; phones stay on the
    debug-signed Gen 3.19 (encrypted + minimal-disk, but un-obfuscated/debuggable).
    Revisit obfuscation at the next planned site visit (reinstall the release APK
    by hand, then OTA with the release key thereafter).
  - **Server/ops hardening — TOOLING BUILT (Knox-portable), see
    [docs/SENSOR_SECURITY_RUNBOOK.md](docs/SENSOR_SECURITY_RUNBOOK.md).** The
    **ingest token allowlist is the platform-agnostic kill switch** (a device with
    no token can't POST, regardless of IoT-Hub-vs-Knox management); device-side
    actions sit behind a pluggable `DeviceManager` (`IotHubDeviceManager` now,
    `KnoxDeviceManager` = port-target stub). Tools (all dry-run/alert-only by
    default, `az`-auth):
    - `scripts/sensor_cred.py` — `list`/`revoke`/`rotate` a device's ingest token
      (+ registry-slot disable/wipe; was IoT-identity disable, now the Cosmos
      signing-registry slot). One-command stolen-phone/gateway revoke.
    - `scripts/ota_push.py` — OTA push with **SAS hygiene** (short TTL default 7 d
      not 90; hand-built URL not `--full-uri`) + `lock-apks` (private container).
      **PER-DEVICE SAS (2026-06-19):** each phone gets its own blob path
      (`apks/<device>/app-X.apk`) + own SAS — no shared OTA credential; `revoke-ota
      <device>` kills one phone's OTA (deletes its blobs) without touching others.
      Distinct *blobs* are what make tokens per-phone (a service SAS is
      deterministic), and it avoids the stored-access-policy 5/container limit so it
      scales. Verified live: GRANITE phones now carry distinct SAS (were identical).
      Knox replaces this path with Knox E-FOTA/Manage.
    - `scripts/quarantine_watch.py` — per-device anomaly quarantine (FP spike /
      impossible cadence / GPS jump → `sensor_cred.do_revoke`). **DEPLOYED
      ALERT-ONLY 2026-06-19** as Container App **`drone-audio-quarantine-watch`**
      (`quarantine-watch:v1`, 0.25 vCPU, min=max=1, scans every 300 s; verified
      `[alert-only] no anomalies`). Passwordless: Cosmos via the shared MI
      (DefaultAzureCredential — read queries need no new role), Redis via the
      `redis-url` secret; the script keeps an `az`-CLI fallback for local
      operator runs. **Logs anomalies to Log Analytics, takes NO action** — real
      alert *delivery* is a later add. Flip to enforce = one env change
      (`QUARANTINE_ENFORCE=1`) only AFTER thresholds are tuned: auto-revoking the
      shared `ARGOS-SHAW-*` gateway on a false positive would drop every Shaw
      station, so enforce stays OFF. **SUSPENDS** (recoverable token kill), never
      disables the anchor; flood rule judges captured-time span (not arrival
      count) so reconnect catch-up isn't mistaken for a flood. TF
      `quarantine_watch.tf` (count-gated `quarantine_watch_enabled`, off by
      default; image built from `scripts/Dockerfile.quarantine`, context `scripts/`).
    - `scripts/twin_refresh.py` — **cloud half of remote recovery** *(HISTORICAL —
      IoT-twin tooling, dead post-cutover; config now reconciles via the signed
      `/v1/device-config` the device polls)*. It reconciled each twin's
      `desired.config.ingest_token` against the live allowlist + re-minted the short
      OTA SAS. No twins exist anymore; the equivalent is the server-side
      `/v1/device-config` payload.
    - **ANCHOR GUARDRAIL:** `sensor_cred.py revoke` is data-plane-only and
      *recoverable* by default. **Post-cutover the durable recovery anchor is the
      device's signing key + the Cosmos registry** (was the IoT identity, now gone) —
      a merely-offline-but-trusted device keeps its key/registry slot so it can
      self-recover via `ConfigPoller`/`KeyRotator` on wake; only `--compromised`/`--wipe`
      revokes the registry slot (hand-only, for a genuinely lost/hostile device).
    - Ingest tokens / signing keys are per-device & revocable — key `rotate` is
      recovery-safe (`KeyRotator` re-pulls config + rotates from the signed endpoint);
      `ARGOS-SH*` gateway token is the priority to rotate.
- **Simulator audio sources** (precedence in `BurstSynth.burst`): **positive
  injection** (scheduled drone + `real_clip_dir` available) > `sim_clips/`
  sample-clip replay > synthetic. **Sample-clip replay** is the realistic
  ambient default: each device randomly picks one long `.wav` (the 1-hour 8 kHz
  Shaw replay clips — real ambient + 2 real drones + 6 AE false positives at
  known slots) and streams it as **sequential 5 s clips, looping**, resampled to
  16 kHz; read on demand. **Positive injection** is the ONLY path that produces
  *confirmable* detections under load: the 8 kHz replay's embedded drones don't
  fire the 16 kHz detector (blade-pass harmonics above the 4 kHz Nyquist are
  gone), so when the fleet schedules a "drone" (`FLEET_DRONE_MODE=random` +
  `FLEET_DRONE_PROB`) the burst is served from `data/sim_positives/` — real
  16 kHz USAFA drone clips (Autel 450 / Hunter) baked into the image — instead of
  the ambient window. At a 5 s cadence, `FLEET_DRONE_PROB≈0.0012` ≈ **1
  confirmable detection / sensor / hour** (kept low so a load test isn't
  flooded). Ground truth logs `<file>@<offset>s` for ambient and
  `positive-inject` for injected drones. WAVs in `simulator/data/sim_clips/` are
  tracked via Git LFS (large); `simulator/data/sim_positives/` clips are baked in.
  - **Staggered emission:** `Fleet._run_cycle` spreads each cycle's N bursts
    evenly across the cadence window (device i waits `i·cadence/N`) instead of
    XADDing all N at once. Real sensors aren't phase-synchronized; a synchronized
    batch arrives at the single-replica voice gate together and self-inflates
    data→detect latency (the injected positive queues behind the ambient bursts).
    This was why sim detections measured ~1.3–2.7 s vs real phones' ~0.8 s median.
- **Mock-by-default models.** detector/validator run with a mock AE/Kilo (no
  TensorFlow runtime) so the cascade is testable locally; set `PRIMARY_MODE=real`
  (detector) / `VALIDATOR_BACKEND=kilo` with real artifacts.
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
managed identity, Cosmos (serverless + TTL; incl. the `device_keys`/`device_slots`
signing registry), a Container Apps environment, and all apps — `ingest` (HTTPS,
also hosts the signed management endpoints), `detector`/`validator`/
`tak_publisher` (internal; live scalers are now **CPU 65%** on the hot-path
consumers — redis-streams PEL never fired on lag; tak-publisher keeps it),
`admin`/`review` (HTTPS),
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

**Terraform apply discipline (read before any apply):**
- **Do NOT run a blanket `terraform apply`.** Use **targeted** applies for a
  single resource: `terraform apply -target=azurerm_container_app.<x> -var=...`.
  Roll image changes **out of band** (`az containerapp update --image`) — images
  are `lifecycle.ignore_changes`d, so TF never pushes them.
- **A full `terraform plan/apply` needs the apply-time vars** or it shows false
  **destroys**: pass `qst_*` creds (Shaw bridge is `count`-gated on
  `qst_client_secret`) **and** `webcam_bridge_enabled=true` (+ images). None live
  in `mchmr.auto.tfvars`. With those vars, a full plan is otherwise in sync for
  the data-plane services (ast_filter/detector/validator/bridges).
- **Known standing drift (2026-06): `admin` + `review` container apps.** Their
  deployed config (e.g. `REVIEW_BLOB_CONNECTION_STRING` secret/env, admin v13/
  review v19) is **ahead of the committed `.tf`**, so a full apply would *revert*
  them. Land the admin/review `.tf` changes before any apply that touches them;
  until then keep applies targeted to the resource you're changing.
- **A targeted apply reverts out-of-band env on THAT resource.** Lesson from
  2026-06-12: the teardown's targeted validator apply silently flipped
  `VALIDATOR_BACKEND` from the live out-of-band `ganon-v4` back to the stale TF
  default `kilo` — the production validator ran Kilo for ~2 min before the log
  line `backend=kilo-lani` gave it away. Before any apply that touches an app,
  diff its live env (`az containerapp show ... env`) against the `.tf`, and keep
  TF variable defaults equal to production truth (validator_backend now defaults
  `ganon-v4`).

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

### Open ToDos (opened 2026-07-02)
1. ~~Pause/inspect the SAS/blob listener~~ **LIVE 2026-07-03.** Was paused
   2026-07-02 (`RECV_POLL_ENABLED=0`) so the first real sender packets accumulated
   for inspection. Inspected 6 RedVox/ENSCO packets (Honolulu, `group=HI`,
   `device_id=HNL01`, 8 kHz mono 4.096 s) and found + fixed two payload mismatches:
   the feed sends `start_time` (not `captured_ms`) so bursts were stamped at upload
   time, and `location.{lat,lon,alt}` was dropped. Also verified the whole pipeline
   handles gov 8 kHz on `audio_bursts` (main detector upsamples to 16 k; Specter
   skips via `MIN_SAMPLE_RATE=16000`; resampler no-op to `audio_bursts_8k`; Silero
   resamples; archiver writes 8 kHz; validator native 8 k). Now **LIVE**: image
   `gov-receiver:live-v1`, `RECV_POLL_ENABLED=1` / TF `var.gov_poll_enabled=true`
   (default flipped). Device id is `HNL01` (no `-SAS` suffix), site **Honolulu**
   (new first-class site; `group HI`→Honolulu). `origin=gov` ⇒ archived to
   `prod/HNL01/…`.
2. ~~Implement a SoH history~~ **DONE 2026-07-02.** Per-device SoH time series:
   ingest writes one Cosmos `soh_history` doc per verified `/v1/soh` heartbeat
   (payload as-is — schema varies per sensor type; PK `/device_id`, id
   `{device_id}:{captured_ms}` = replay-idempotent, best-effort off the hot path
   via `asyncio.to_thread`). **RETENTION: kept indefinitely** (`default_ttl = -1`,
   per-doc `ttl` may still override) with a **lean index** (only `captured_ms`
   indexed; the schema-less payload excluded) so write-RU + storage stay flat as
   history grows (~0.4 GB/sensor/yr @ 60 s ≈ $0.10/mo/sensor-yr). The latest-value
   Redis `sensors:soh` is unchanged (Sensors tab). Admin: `GET
   /api/sensors/{device_id}/soh?hours=N` (site-RBAC'd) + a per-row **history ▾**
   expander on Sensors — three small-multiple panels (battery % / temp °C / signal
   dBm, wifi+cell direct-labeled), **6h/24h/7d/30d/90d/1y/all** ranges, hover
   crosshair+tooltip, accessible table toggle. **Adaptive read**: raw points when a
   window holds ≤3000 docs, else server-side time-bucket **averages** (Cosmos
   `GROUP BY FLOOR(captured_ms/bucket)`, ≤1500 pts, "downsampled" hinted in the UI)
   — so any span from 6 h to years renders bounded without a rollup table. TF:
   `azurerm_cosmosdb_sql_container.soh_history` (applied). Images:
   `drone-audio-ingest:soh-history-v1` (rev 37) + `drone-audio-admin:soh-longterm-v1`
   (rev 97). Cost: ~7 RU/write ⇒ <$1/mo today; ~$12/mo @100 sensors; at 300+
   lengthen per-device `soh_interval_s` (COST_MODEL lever #3). No data is ever
   expired; a precomputed rollup table is only a future *read-perf* optimization,
   not a retention one.

**Live in Azure (usgovtexas compute, usgovvirginia data):** the 6 service apps are
deployed on **real images** and Healthy. (`simulator` + `shaw_bridge` were
**disabled/removed 2026-07-02** — see their rows; Argos remote is permanently
down.) The
full chain is verified end to end: simulator/phones → Redis → detector
candidates → validator **CONFIRMED** → **Cosmos (201)** → admin. The management
plane is the **device-signed HTTPS endpoints** on `ingest` (Barrel Proof) + the
Cosmos `device_keys`/`device_slots` registry — **IoT Hub + DPS are DECOMMISSIONED**
(both hubs deleted 2026-06-20; `azurerm_iothub.main` removed from TF state,
`iothub.tf` tombstoned). 33 Shaw sensors (token feeders) + 2 real phones
(GRANITE-003/004, signed) are live; the Shaw bridge live-pulls QST audio for the
active SH stations.

Still open:
- **IoT-CUTOVER COMPLETE — Azure IoT Hub fully DECOMMISSIONED (2026-06-20).** Both
  hubs (prod + the F1 sim hub) were **deleted**; `azurerm_iothub.main` was
  `terraform state rm`'d and `iothub.tf` tombstoned to `iothub.tf.decommissioned`.
  **There is no IoT Hub, DPS, device twin, C2D, or D2C telemetry anywhere.** The
  management plane is now the **device-signed "Barrel Proof" HTTPS endpoints on
  `ingest`** + the Cosmos `device_keys`/`device_slots` registry: identity/keys
  (ES256 Android-Keystore; Proofmark `kid`), enrollment (`/v1/enrollment/*`,
  Knox-OTP auto-accept or admin Pending-Phones approval), key rotation (phone
  `KeyRotator`), SoH (`SohUploader` → `/v1/soh` → `sensors:soh`), and config/OTA/
  commands (`ConfigPoller` → `/v1/device-config`, replacing twin desired + C2D +
  IoT OTA). Enforce is **per-origin** (`INGEST_ENFORCE_SIGNED_PREFIXES=GRANITE-` →
  phones must sign; token feeders exempt). **Phone runs IoT-free**
  (`AppConfig.iotEnabled=false`, `IotHubManager` gated off). **Recovery anchor is
  now the signing key + Cosmos registry** (a dark device self-recovers via
  ConfigPoller/KeyRotator, re-enroll regenerates the key) — no longer the IoT
  identity. **Admin** Registered tab reads the registry (`ADMIN_DEVICES_SOURCE=registry`;
  the `iothub` path is dead) + a new **Pending Phones** page; Sensors tab SoH from
  `sensors:soh` + a key stoplight from `sensors:keystate`. **Simulator** runs
  `SIM_MGMT_MODE=local` + `SIM_SIGNED=1` (signs bursts AND SoH like a real phone).
  **New component:** `gov_receiver` (Container App `drone-audio-gov-receiver`) — a
  TEMPORARY dual-path A/B latency harness for a gov `zip{json,wav}` feed (SAS/blob
  → `<src>-SAS` archived vs DIRECT `/gov/upload` → `<src>-RDS` not archived);
  `archiver` `SKIP_ORIGINS=sim,gov-noarchive`; teardown reminder in `gov_receiver.tf`.
  **Cost:** IoT Hub S1 + DPS spend ELIMINATED (the plane rides the existing ingest
  Container App + Cosmos). **TF to land out-of-band:** `INGEST_ENFORCE_SIGNED_PREFIXES`,
  `ADMIN_DEVICES_SOURCE=registry`, `ARCHIVER_SKIP_ORIGINS=sim,gov-noarchive`,
  `SIM_MGMT_MODE=local`, and `gov_receiver.tf`. Codewords: Bonded (phone) ·
  Rickhouse (enrollment) · Barrel Proof (signed protocol) · White Dog (pending
  phone) · Proofmark (kid).
- **Ingest PER-DEVICE auth — ENFORCED LIVE 2026-06-13 (`ingest:perdev-auth-v2`).**
  Closes the top remaining red-team item (ingest was an open, unauthenticated
  injection point → fake detections → CoT/archive poisoning). Ingest now reads
  **`INGEST_AUTH_TOKENS`** = a JSON `{token: owner}` map (secret, env-ref). A
  token's `owner` is matched against the burst's `x-device-id`: an exact id
  (per-device, e.g. a phone — a leaked phone token can't spoof another device),
  or a trailing-`*` **prefix** (gateway scope, e.g. the Shaw bridge's
  `ARGOS-SHAW-*`); bare `*` = any device (legacy single `INGEST_AUTH_TOKEN` folds
  in as a `*` token for back-compat). Empty map = auth disabled (dev). Code:
  `ingest/config.py` (`__post_init__` builds the map) + `app.py`
  `_check_auth`/`_owner_allows` (constant-time token compare, then 401 unknown /
  403 wrong-device). **Live tokens:** PHONE-PATRICK-003/004 each have their OWN
  device-bound token (historically pushed via IoT Hub twin `config.ingestToken`;
  post-cutover the phone learns config via the signed `/v1/device-config` — no IoT,
  no rebuild); shaw-bridge has a gateway token
  bound to `ARGOS-SHAW-*` (`SHAW_INGEST_TOKEN` secret). Rolled with ZERO feeder
  drops (all phones + 9 Shaw stations stayed fresh through the flip). Verified:
  unauth→401, cross-device token→403, correct device→accepted. **Rollback:**
  `az containerapp update -g BattleLabAFTAC -n drone-audio-ingest --remove-env-vars
  INGEST_AUTH_TOKENS`. Token secrets generated at rollout (not in repo). NOTE:
  not yet in `ingest.tf` (set out-of-band as a secret + env) — a full ingest
  apply would revert auth to OFF; land `INGEST_AUTH_TOKENS` in TF before any such
  apply, or keep targeted. Simulator is unaffected (writes Redis directly, not
  ingest); webcam-bridge needs a gateway token before re-enabling. **2026-06-19
  (`ingest:codeword-v1`):** allowlist owners re-labeled to the **codeword data-plane
  ids** (`GRANITE-003`/`GRANITE-004`; token values unchanged) and a new out-of-band
  env **`INGEST_DEVICE_MAP`** (JSON `{device_id:{site,origin}}`) makes ingest stamp
  site+origin SERVER-side (phones no longer send them) — also **not in `ingest.tf`**,
  same drift caveat as `INGEST_AUTH_TOKENS`. See the Gen 3.20 identity-obfuscation
  note above.
- **GANON v6p "Phantom" promoted to cloud (2026-06-12, mid-500-sim).** The
  validator now runs the **v6 detection science** with the prior v4 perf layer
  re-ported in the `ganon-v4` repo (STFT pad-trim + fused template+detect chunk
  worker + in-process no-pool path for single candidates; all byte-identical vs
  two-pool, validated locally). Rolled out-of-band: `validator:v6p-fused-v1`
  (revision 0000047 Healthy, old drained, live CONFIRM verified ~60 s after
  start) + `admin:v32` (Replay bundles the same pkg; whole-blob replay ~5×
  faster). New detections carry `validator=ganon-v6p`. Knob escape hatches:
  `GANON_PAD_TRIM=0`, `GANON_FUSED_CHUNKS=0`. NOTE (from the GANON developer):
  the science is calibrated for **8.2 s windows**; our candidates are 5 s
  bursts, which scores correctly (verified: same drone corr 5 s 0.69 vs 8.2 s
  0.67) but with a **less confident TP gate** (ProbTP 0.82 vs 0.98 on the same
  drone) — marginal candidates near the 0.60 gate may be lost vs an 8.2 s
  window. Pre-existing pipeline property (not a v6p change); fix would be
  buffering ~2 bursts per device in the validator.
  **HGB CASCADE PROMOTED TO PRODUCTION 2026-06-19 (per user directive, eyes-open
  recall tradeoff).** The validator's detection config was flipped from the RF gate
  (`drone_8.2WAV.json`, single RandomForest @0.60) to the **HGB cascade**
  (`cascade_shaw_drone_8.2WAV_stage10.0_stage20.0.json`, 2-stage HistGradientBoosting,
  stage1 @0.98 / stage2 @0.0 — thresholds confirmed intended; the `…stage10.0…`
  filename is misleading, content is authoritative). **ENV-VAR-PREFIX GOTCHA (cost
  ~the whole flip): the validator config reads `VALIDATOR_`-prefixed env** (`_env` →
  `os.environ["VALIDATOR_"+name]`). The first flip set **bare** `GANON_V4_DET_CONFIG`/
  `GANON_V4_NAME` — silently ignored, so the validator stayed on the **RF default**
  (`drone_8.2WAV.json`) for ~2 h while a dead bare env sat next to it (the
  `backend=ganon-v6p` log was the tell, not "stale"). Fixed by setting the correctly
  prefixed **`VALIDATOR_GANON_V4_DET_CONFIG=cascade_…json` + `VALIDATOR_GANON_V4_NAME=ganon-v6p-cascade`**
  and removing the bare ones — log now reads **`backend=ganon-v6p-cascade`** (genuinely
  on cascade). The cascade config + `models/…__stage{1,2,3}.joblib` are bundled in
  `win10s-v1`; the hardcoded `/home/kgoddard/…` path auto-resolves to the bundled
  `models/`. **TEMPLATE-BANK NOTE (false alarm — resolved):** production has out-of-band
  **`VALIDATOR_GANON_V4_BANK=templates_shaw_drones_2temps.npz`** vs the eval/fixture's
  `templates_drones_2temps.npz` — but the two `.npz` are **BYTE-IDENTICAL** (same
  sha256 `0f58a32a…`, same 2 templates; two copies of one bank). Re-running with the
  Shaw bank gave **identical** recall (RF 32/38, cascade 20/21 @5s/10s), so the fixture
  IS production-faithful and the bank name difference is cosmetic.
  **TRADEOFF (measured w/ generic bank):** the cascade **roughly halves Shaw recall**
  vs RF on the 87 positives; tighter TP/FP gate, not a recall win. Quiet-room FP class
  it suppresses is already floored out (−50 dBFS), so the FP benefit is largely
  redundant — recommendation was KEEP RF, user chose cascade. **Reversible:** set
  `VALIDATOR_GANON_V4_DET_CONFIG=drone_8.2WAV.json` (+ `VALIDATOR_GANON_V4_NAME=ganon-v6p`).
  Cascade `detect()` uses multiprocessing (vs RF's in-process no-pool) → heavier per
  candidate; watch validator CPU/latency. Fixture: `data/examples/shaw_known_positives_2026-06-19`.
  **10 s window — IMPLEMENTED + DEPLOYED 2026-06-19 (`validator:win10s-v1`).**
  The validator now prepends each device's previous **contiguous** candidate burst
  so GANON scores a ~10 s window (`WINDOW_BURSTS=2`, default; stitch only if the
  two captured_ms are within `WINDOW_MAX_GAP_MS=7000`, so unrelated/earlier bursts
  aren't spliced; first burst of an event still runs at 5 s). `pipeline.py` keeps a
  per-device last-burst PCM cache, updated synchronously (no race across concurrent
  same-device candidates). **Why:** an offline cascade eval on the 87 Shaw field
  positives (`../yamnet-drone-detector/detection-audio`, faithful prod config —
  `templates_drones_2temps.npz`/`drone_8.2WAV.json`/`ganon_config_8.2s.json`) found
  the loss is at **Phantom, not AE**: AE fires on 23/24, but Phantom confirmed only
  5/24 on 5 s bursts → **8/24 at 10 s windows** (recovers the window-loss subset).
  The remaining misses are a **template-coverage gap** (13/18 didn't fire even
  full-clip) — needs new templates, NOT addressed here (Shaw-recall focus only).
  Watch FP rate (a longer window + v6p's indoor-FP lean — see the memory). Set
  `VALIDATOR_WINDOW_BURSTS=1` to revert to 5 s. See memory `phantom-recall-gap-5s`.
- **ML cascade is REAL: Silero voice → Angels Envy detector → GANON v6p validator.**
  The **detector primary is Angels Envy** (`DETECTOR_PRIMARY_MODEL=angels-envy`,
  `detector:reclaim-v1`, reads `audio_bursts` 16 kHz); Kilo Lani is the selectable
  alternate detector (`DETECTOR_PRIMARY_MODEL=kilo`, reads `audio_bursts_8k`). The
  **validator is GANON v4** (`VALIDATOR_BACKEND=ganon-v4`); Kilo + mock stay
  selectable. Swap models by building a new image tag + `az containerapp update
  --image` + the relevant `*_MODE`/`BACKEND` env.
- **Detector RMS loudness floor (= Angels Envy Triple Oak) — ROLLED & LIVE
  (since 2026-06-13, `detector:secfix-v2`).** A −50 dBFS pre-scoring floor (`detector/loudness.py`,
  `DETECTOR_RMS_FLOOR_DBFS`, applied in `pipeline.run()` before `score_batch`;
  `model_version=triple-oak`) skips near-silent bursts so
  AE/GANON can't hallucinate a drone in the quiet-room noise floor. Why: a
  3-version GANON replay on real Patrick-phone audio (no drone — phones in a
  bedroom) showed v4/v6/v6p all false-fire on **near-silent** audio; YAMNet
  classifies those chunks as **Silence 0.90** at **~−68 dBFS**, while real Shaw
  drones sit at **~−28 dBFS**. Validated on the shipped helper: **−50 dBFS kills
  22/22 observed bedroom FPs and keeps 84/84 real Shaw field detections**
  (`yamnet-drone-detector/detection-audio/`, the frequency-appropriate recall
  set — NOT USAFA). A YAMNet "Silence" scene-veto was rejected (kills ~half the
  real drones — faint drones also read as Silence; level, not class, separates
  them). **Live status (verified 2026-06-15):** the floor shipped in
  `detector:secfix-v2` (active detector revision since 2026-06-13) at the code
  defaults (`rms_floor=-50`, `model_version=triple-oak`) — no env needed. Working:
  recent detections stamp `model_version=triple-oak`, and the quiet Patrick phones
  (~−67 dBFS, re-measured live) produce ZERO new detections (every Patrick entry
  in the `detections` stream is an old `clean` pre-floor doc). An eval fixture of
  this exact quiet-room case (`PHONE-PATRICK-004` 2026-06-12 16:00 block + GANON
  v4/v6/v6p per-chunk outputs — FP counts 58/108/114, all false positives) lives
  in `data/examples/quiet_room_patrick_2026-06-12/` for regression testing.
  Disable with `DETECTOR_RMS_FLOOR_DBFS=-120`.
- **Voice gate → SIDECAR (off the detection hot path) — ROLLED 2026-06-18.** The
  voice gate was a serial relay (`audio_bursts_raw` → tag → `audio_bursts`) sitting
  *ahead* of the detector, adding ~17 ms (+ a Redis hop + its batch wait) to
  data→detect for a verdict nothing reads until archive time. Now a **parallel
  consumer group** (`ast`) on `audio_bursts`: it scores voice and writes
  `voice:<msg_id>` (TTL 3 h, keyed by the stream entry id); the **archiver joins
  that verdict at flush** to do the PII strip. `audio_bursts_raw` is **retired** —
  producers (ingest/sim) write `audio_bursts` directly; the detector sees a burst
  the instant it's XADDed. **Blocker found + fixed before rolling
  (`5e37c06`):** the gate had `xack(*all_ids)` unconditionally while verdicts were
  only written for decoded/scored bursts — with the archiver's fail-closed strip
  (`ARCHIVER_VOICE_FAIL_CLOSED=true`) that silently deleted healthy audio (acked ⇒
  out of PEL ⇒ never re-scored). Now **ack-after-durable-verdict**: a burst is
  acked only once its verdict is in Redis; transient failures stay pending for the
  reclaim path; an undecodable burst gets an explicit fail-closed verdict so it
  acks terminally. Covered by `ast_filter/tests/test_pipeline_ack.py`.
  **Cutover sequence run (R&D, downtime OK):** (A) rolled ingest out-of-band to
  `sidecar-v1` + `INGEST_REDIS_STREAM=audio_bursts` (preserving `INGEST_AUTH_TOKENS`
  — a full ingest TF apply would strip it; left as known drift) so the detector
  never starved; (B) **targeted** `terraform apply -target=azurerm_container_app.ast_filter`
  (force-new rename `drone-audio-ast-filter` → `drone-audio-voice-filter`,
  `-var=ast_filter_image=…voice-filter:sidecar-v1`); (C) rolled `archiver` +
  `detector` + `admin` to `sidecar-v1`. **Verified:** `audio_bursts` groups =
  `[archiver, ast, detector, resampler]`, gate `ast` pending=0 (keeping up),
  verdicts writing, detector hot, `audio_bursts_raw` empty. Knobs:
  `AST_VERDICT_PREFIX`/`AST_VERDICT_TTL_S` (gate),
  `ARCHIVER_VERDICT_PREFIX`/`ARCHIVER_VOICE_FAIL_CLOSED` (archiver). Net: ~one Redis
  hop + the gate's batch wait off the data→detect latency floor. NOTE: simulator
  (`simulator_enabled=false`) was left out of the TF apply — targeting it would
  destroy the staged-off app; its `audio_bursts` env applies when re-enabled.
- ~~resampler + archiver have no cloud Container App yet~~ — **both deployed**
  (`resampler:reclaim-v1` min3, `archiver:leak-fix-v3`); `audio_bursts_8k` is
  produced in cloud and the review live-tap is hot.
- **TAK — FreeTAKServer REMOVED 2026-06-13, replaced by a lightweight test
  receiver (`tak_receiver/`).** tak_publisher runs `sink=tak` →
  `drone-audio-tak-receiver:8087` (internal TCP); the receiver parses
  newline-delimited CoT → Redis `cot_received` → admin **TAK** tab (table +
  map). Verified end-to-end: the publisher's `a-f-G-E-S` presence heartbeat
  lands in the tab within ~30 s. This is a transport diagnostic, NOT a real TAK
  server (no relay, no EUD mgmt, no ATAK client). Set `tak_sink=drop` to
  log-only, or `tak_receiver_enabled=false` to remove the receiver. Below: the
  original FTS removal note + historical FreeTAKServer setup, for reference.
- **(removed) FreeTAKServer + web UI** — tak_publisher had `sink=tak`. FTS
  (core + web UI), `fts.tf`, the
  `fts_proxy/` nginx sidecar, the `fts_*` vars, and the TF state were all
  deleted. Why: external + open (default admin/password, ephemeral state, the
  status widget never worked) and **never actually used** — no real ATAK/WinTAK
  client ever connected, so it only relayed into a void. To bring back a TAK
  endpoint: stand up a server, set `TAKPUB_TAK_HOST` + `tak_sink=tak`. The
  publisher's heartbeat + PEL-redelivery + dedup fixes remain in its image. The
  historical FreeTAKServer setup notes are kept below for reference only.
- **(historical) FreeTAKServer + web UI** (`fts.tf`, deleted 2026-06-13).
  tak_publisher ran `sink=tak` → plain TCP `drone-audio-fts:8087` (verified
  "connected to TAK" in its logs; UI login + dashboard verified over HTTPS).
  Hard-won Container Apps gotchas baked into fts.tf: (1) azurerm 4.60 has no
  `additionalPortMappings`, so the FTS REST port 19023 is az-YAML-patched out
  of band with `ignore_changes=[ingress]`; (2) **TCP-ingress apps are reached
  app-to-app by BARE APP NAME + exposedPort** — the `.internal.<domain>` FQDN
  times out for raw TCP; (3) the FTS UI **binds** to `FTS_UI_EXPOSED_IP`
  (must be 0.0.0.0, not a FQDN) and needs its SQLite URI pointed at a writable
  dir (`/tmp`, no volume); (4) `FTS_API_ADDRESS` is likewise the REST API's
  **bind** address (must be 0.0.0.0 — an app-name value silently kills the
  19023 listener and every UI login 500s with connection-reset; fixed
  2026-06-12 same day). KNOWN LIMITATION: the dashboard's live system-status
  widget runs `io.connect("http://<FTS_IP>:19023")` **from the browser** —
  unreachable in this topology (internal hostname + would be blocked as mixed
  content anyway), so that one widget shows a "connection issue" snack and
  hides; login, users, server pages are server-side rendered and work. A real
  fix needs a reverse proxy + UI template override; the widget is cosmetic.
  FTS state is ephemeral (acceptable for CoT relay);
  default UI login admin/password — change after first login. **CoT verified
  end-to-end 2026-06-12** with injected test detections — which exposed and
  fixed two tak_publisher bugs (`tak_publisher:fts-hb-v1`): (1) **TCP
  blackhole**: after an FTS restart, the FIRST write to the dead socket
  "succeeds" into the kernel buffer — the event was acked and silently lost;
  fixed with a **30 s CoT ping heartbeat** (`TAK_HEARTBEAT_S`) that detects the
  dead peer and reconnects (also keeps the publisher visible to FTS as a live
  client). (2) **"will redeliver" never redelivered**: `>` reads never revisit
  unacked PEL entries (the archiver/validator reclaim fix had not landed here)
  — the pipeline now re-reads its own PEL + XPENDING→XCLAIMs dead consumers'
  orphans every `REDELIVER_INTERVAL_S` (60 s); dedup marks an id seen only
  AFTER a successful send, so a redelivered failure isn't dropped as a
  "duplicate" (mark-on-check would have acked it unsent).
- ~~**Phone DPS path 401s**~~ — **OBSOLETE / RESOLVED by the IoT-cutover
  (2026-06-20).** Phones no longer use IoT Hub or DPS at all — identity is the
  Barrel Proof signing key + Cosmos registry; enrollment is `/v1/enrollment/*`
  (Knox OTP). There is no DPS symmetric-key path to fix.
- **`webcam_bridge`** (public-webcam live audio → ingest, `origin=webcam`,
  yt-dlp+ffmpeg → 16 kHz FLAC) is **staged OFF as of 2026-06-12** (app destroyed
  via `webcam_bridge_enabled=false` targeted apply; `webcam-bridge:v2` stays in
  ACR — re-enable with `-var=webcam_bridge_enabled=true -var=webcam_bridge_image=…`).
  Everything below was verified while deployed and still applies on re-enable.
  IoT device `WEBCAM-PANAMA-FEEDER` registered (`origin=webcam`).
  Confirmed end-to-end: real Panama-feeder audio → 16 kHz FLAC → ingest →
  `audio_bursts` → `sensors:audio` heartbeat. Roster ships one feed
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
- **Scaling + latency at 500 sensors (2026-06-11 session) — READ THIS before scaling.**
  Hard-won findings from driving the sim to 500:
  - **Every stream consumer name MUST be per-replica (= hostname).** ast had this;
    **detector / validator / resampler did NOT** (hard-coded `detector-1` /
    `validator-1` / `resampler-1`) → all replicas shared ONE consumer identity →
    the group couldn't distribute → scaling them did nothing (one effective
    worker), and the streams pinned at their MAXLEN caps. FIXED: all three now key
    on hostname. If you add a stream consumer, default `CONSUMER` to
    `f"<name>-{socket.gethostname()}"`.
  - **The detector gate batches Redis across the read.** Per-burst it was
    `is_suppressed` (1 RT) + `append` (1 RT) + `XACK` (1 RT) → ~3 round-trips ×
    100 bursts/s = a round-trip flood that pinned the **C1 Redis** (~1100 ops/s
    ceiling; CPU only ~20%). `_handle_batch` now pipelines all suppression checks
    in one RT, all appends in one RT, and acks the whole read in one RT (~5-10×
    fewer round-trips). Same pattern should be applied to ast-filter + validator.
  - **The ~1.2s+ latency floor is INFRA, not capacity** (proven: 8 detector
    replicas == 4; more replicas don't help, they add Redis connection contention
    and ops/s *drops*). Two causes: (1) **Cosmos was cross-region** — data plane
    was in usgovvirginia, compute in usgovtexas → ~30-40ms per Cosmos round-trip
    on the validator's confirm path — **RESOLVED 2026-06-11: Cosmos migrated to
    usgovtexas** (see Status); (2) the **C1 Redis round-trip flood** above.
    Remaining levers: batch Redis in ast-filter + validator (free), **C1→P1
    Redis** (~$3.5k/yr Gov — no longer "last resort": measured 2026-06-11 at
    500 sensors the C1 runs serverLoad avg 40%/peak 58%, so 1k extrapolates to
    ~80%+ = the wall. Decision: skip C2/C3 and go straight to P1 when
    serverLoad sustains >70% during the 1k ramp — dedicated cores, ~3×
    bandwidth, clustering path, VNet. Full rule in docs/STRESS_TEST_1K.md.)
  - **CPU-based autoscaling does NOT work for these stages** — they're I/O-bound on
    Redis, so they sit <65% CPU while the queue backs up; the scaler never fires.
    The real fix is queue-depth/lag-based scaling (the `qdepth` emitter in
    `detector/qdepth.py` can feed it). For constant load, just provision the mins.
  - **Env vCPU budget is tight** — a detector rollout runs old+new together; at
    high mins that 2× overlap won't schedule → "Degraded / 0/N ready". Keep mins
    modest; revert band-aid bumps after.
- **Pipeline Status page** at `/pipeline` on the admin: live per-group **lag**
  (the real keeping-up signal; XLEN/cap is shown but never alarmed for grouped
  streams — they pin at cap by design) + servers-vs-min/max + the operator's
  last-3 reports + a cost estimate (Container Apps vs reserved-VM crossover).
  Reports POST to `/api/pipeline/report` with `ADMIN_REPORT_TOKEN` (set live,
  NOT yet in admin.tf); Redis-backed store.
- **Archiver PEL leak — FIXED.** It read `>` only and Redis 6.0 has no XAUTOCLAIM,
  so entries delivered to dead consumers orphaned in the group PEL (~423k). Added
  `reclaim_orphans` (XPENDING idle-filtered → XCLAIM existing / XACK trimmed; note
  XCLAIM returns `(None,None)` for trimmed) on startup + every 5 min.
- **Validator PEL leak + ghost backlog — FIXED (2026-06-11, `validator:b32-reclaim-v1`
  + `admin:v31`).** Same XAUTOCLAIM bug as the archiver: the validator's `_reclaim`
  called XAUTOCLAIM, which doesn't exist on Redis 6.0 — the broad `except` logged it
  at DEBUG, so reclaim was a **silent no-op in cloud forever**. Combined with
  per-replica hostname consumer names (correct) + restart churn, the group hit 188
  dead consumers + 214 permanently-pending orphans. The validator was actually
  CAUGHT UP — it only *looked* behind because (a) those orphans never drained and
  (b) the admin /pipeline page alarmed on `XLEN/cap`, and a grouped stream pins at
  its MAXLEN cap by design (acked entries persist until trim). Fixes: validator
  `_reclaim` rewritten to the archiver's XPENDING→XCLAIM pattern + a
  `_sweep_dead_consumers` (XGROUP DELCONSUMER for empty consumers idle >
  `VALIDATOR_SWEEP_IDLE_MS`, default 15 min), both on startup then every
  `VALIDATOR_MAINTENANCE_INTERVAL_S` (300); `BATCH_COUNT` default 100→32 (100 let
  one replica hog ~10 MB of candidates + defer acks while siblings idled); admin
  /pipeline now computes per-group **lag** (newest-id minus last-delivered-id, in
  seconds) and alarms on that, never on `%` of cap for grouped streams.
- **Cosmos → Texas co-location — DONE (2026-06-11, supervised).** Serverless
  Cosmos is single-region, so the in-place TF idea was off the table; the move
  was: new serverless account **`drone-audio-detections-mchmr-tx`** in
  usgovtexas (same `drone` DB, all 5 containers, same MI role assignment) →
  bulk + delta data copy (all docs; per-doc `ttl` recomputed against original
  `_ts` so absolute expiry was preserved; ~7.8k detections, ~2.8k audio_catalog,
  12 audit; `users`/`signatures` were empty) → the 5 apps' `*_COSMOS_ENDPOINT`
  env repointed out-of-band (validator/ast-filter/archiver/admin/review, new
  revisions verified Healthy + fresh writes landing in Texas) → Virginia account
  `drone-audio-detections-mchmr` deleted. TF reconciled via state surgery
  (`state rm` old + `state mv` from temp `_tx` names); `cosmos.tf` now pins
  `local.compute_location` and `mchmr.auto.tfvars` carries the `-tx` name; a
  targeted cosmos plan is clean. Caveat: copied docs got a fresh Cosmos `_ts`,
  so `_ts`-windowed views (review/admin recent-detections) show pre-migration
  docs as written at cutover time — cosmetic, ages out within the 24 h window.
  **Post-migration casualty found+fixed 2026-06-12: the standalone `qst` app**
  (qst:v6, NOT in this repo's TF) still pointed at the deleted Virginia account,
  and its three QST-only containers (`qst_users` /id, `qst_audit` /actor 1-yr
  TTL, `qst_signatures` /station_name) were never copied. Fixed: containers
  recreated EMPTY on `-tx` (PKs read from the image's code), `COSMOS_ENDPOINT`
  repointed (rev qst--0000007), Cosmos read path verified (login → clean 401).
  **Data in those three containers was lost with the account; recovered
  2026-06-12 where a source existed:** `qst_users` — `test_qst` (analyst)
  re-seeded by writing the Argon2id doc directly (the in-app seed CLI needs a
  TTY `containerapp exec` we couldn't get; login verified 200). `qst_signatures`
  — the **6 reference signatures restored from this repo's
  `review/src/review/seed/signatures.json`** via the QST create API (proper
  lineage/version fields; original ids kept in `legacy_sigid`; the old
  API_MAP's "DB reports 6 signatures" suggests that was the full prior
  contents). `qst_audit` history is gone (Azure support restore of the deleted
  account is the only path, ~30-day window from 2026-06-11). Lesson: a
  data-store migration must inventory CONSUMERS, not just this repo's apps.
  **Follow-on fix — `qst:v7` (2026-06-12):** the QST map page 500'd on
  `/api/map/signatures` — `count_signatures_by_station` used a cross-partition
  `GROUP BY` aggregate, which the **Python Cosmos SDK cannot run** (gateway:
  "only supports 'VALUE <AggregateFunc>'"). Rewritten to `SELECT VALUE
  c.station_name` + client-side count. Shipped as an **overlay image** (`FROM
  qst:v6` + one COPY — the qst app's source tree is NOT on this machine;
  upstream the patch to wherever that source lives). **`qst:v8` (same day):**
  the Metrics/map page was empty because the azure provider never implemented
  the map detection aggregates (v6 capability gap, not a migration break) —
  `get_map_detections` + `get_map_detection_timeseries` now implemented on top
  of `_filtered_detection_docs` (client-side aggregation, same Python-SDK
  no-GROUP-BY constraint; counts clip at the `detections_scan` cap). Both
  overlay patches (v7+v8) need **upstreaming to the qst source tree**, which
  is NOT on this machine. Transient: provider windows filter on `c._ts`, and
  migrated docs carry a fresh `_ts` (2026-06-11), so map windows include
  pre-migration events until ~2026-06-18 (bucket timestamps still show true
  event time).
- **Component-repo split — IN PROGRESS.** Ganon/Kilo/QST each now have their own
  private repo (`ganon-v4`, `kilo-lani`, `qst-client`). Done: Ganon removed from
  this repo; kilo-lani + qst-client created/populated. **Pending:** de-vendor the
  Kilo model+inference and `qst.py` from this tree and wire detector/validator/
  shaw_bridge builds to **pull** them; stand up the ganon-v4 **standalone service**
  (Dockerfile + Redis consumer + TF container app); cut the live validator over to
  a Ganon-free Kilo image. See the Key-decisions bullet + Pointers.
- **This IS the canonical repo (2026-06-12): `jwehlen-cell/drone-audio-sensor-pipeline`
  (private), working copy `~/dev/drone-audio-sensor-pipeline`, origin = GitHub —
  commit and `git push origin main` normally.** History here is clean (the
  proprietary Ganon/QST/Kilo paths were filter-repo-scrubbed before this line of
  history began), so no scrub step is needed for pushes. The OLD working dir
  `~/dev/archive/drone-audio-sensor-azure` is **RETIRED** (full dirty history, no remote;
  its `scripts/publish_pipeline.sh` scrub-publisher built this repo and is now
  historical — do not commit or apply there; its tfstate is renamed `.MOVED-*`).
  Terraform state + all gitignored operational artifacts (model pkgs, sim clips,
  tfvars, `.devices/`) were copied here; a fresh clone still runs
  `scripts/stage_components.sh` to pull model components.
- **QST creds live OUTSIDE this repo** at `../yamnet-drone-detector/.env`
  (`QST_*`); they are NOT committed. Pass them at `terraform apply` for the Shaw
  bridge (see Pointers).

## Review plane — `review/` — RETIRED 2026-06-13

**The `review/` app was deleted** (Container App, `review/` code, `review.tf`, TF
state entry, CI matrix entry, the `review_*` vars + `review_url` output). Reason:
it was **external + unauthenticated** — `/api/detections`, `/api/audio`,
`/api/availability`, signatures, map all returned 200 to anyone on the internet
(the top red-team finding). Its two sensitive views were **ported into the
authenticated `admin/`** (auth + site-RBAC): **Detections** (`/detections`,
browse + right-hand Leaflet map, hour/day/month/all; `admin/repos/detections.py`)
and **Availability** (`/availability`, Live/Hot/Cool/Archive stage boxes;
`admin/repos/catalog.py` incl. `live_coverage`). The review-only features (Live
spectrogram, **Multi** grid, signature library UI, time-window audio retrieval)
were **NOT ported** and are gone with the app — recoverable from git history if
ever needed. The historical design notes below are retained for reference only.

A read-mostly **operator review** service modeled on Argos **QST** ("Quick
Spectrogram Tool"; reverse-engineered in `../qst-extracted`). One FastAPI app
serves a static SPA **and** its `/api/*` **and** a live WebSocket — QST's
single-process monolith shape — reading the **Redis** data plane for live audio
and **Cosmos** for detections + signatures. The browser does the FFT; the server
never computes spectra.

**Pages / capabilities:**
- **Live** — `GET /api/ws/live?device_id=&site=` taps `audio_bursts_8k`, pushes
  raw FLAC; the browser decodes + FFTs into a rolling tail. The tap is an
  ephemeral `XREAD` (never a consumer group, can't steal bursts). Robustness:
  **backfill on connect** (replays the recent buffered tail via `XREVRANGE`, so
  the canvas fills instantly + masks scale-to-zero cold starts), **browser
  auto-reconnect**, a **timeout-resilient loop** (catches Azure Redis
  blocked-read timeouts so a quiet device doesn't kill the feed), and a
  "last burst Xs ago" indicator.
- **Multi** — pick N devices → a grid of independent live spectrograms (one WS
  tap each). Picker lists devices from the **`sensors:audio` heartbeat**
  (audio-delivery liveness, same source as admin's Sensors page) — NOT IoT Hub
  `connection_state`, which wrongly marks bridge-fed Shaw sensors offline.
- **Availability** (`/api/availability`) — audio coverage across **Live (Redis)
  / Hot / Cool / Archive**, each independent, with a device filter. Live from a
  Redis tail scan; **Hot** from a blob list (online, exact); **Cool/Archive**
  from the Cosmos **`audio_catalog`**, tier age-derived from `written_at_ms`
  (no blob walk, no Archive rehydration).
- **Time-window audio** — `GET /api/audio?device_id=&start_ms=&end_ms=` returns
  the bursts ingested in the window (audio base64; the browser stitches). QST's
  `/stream/audio` analog, recent (Redis) tier, keyed on **ingestion** time
  (replayed audio carries historical capture timestamps). Blob-archive tier TBD.
- **Signature library** — `GET/POST/DELETE /api/signatures`. The **6 QST
  reference signatures are seeded in-memory** from a baked file
  (`src/review/seed/signatures.json`) — the cost fix: GCP QST's always-on Cloud
  SQL becomes serverless Cosmos + an in-memory seed, so reference reads cost $0;
  net-new analyst signatures persist to Cosmos `signatures` (no TTL).
- **Detection browse / map / timeseries** — `/api/detections[/facets]`,
  `/api/map/*`. Windowed by Cosmos write time **`_ts`** (NOT `captured_ms` —
  replayed audio's historical capture time hid everything; NOT `confirmed_ms` —
  only ~60% of docs carry it), 24 h window, and **excludes the voice-gate audit**
  (`kind=voice` / `model_name=ast`) so only drone detections show. **`admin`
  carries the identical fix** on its Status page; the voice gate itself is
  untouched.

**Deploy.** `infra/terraform/review.tf` — external HTTPS Container App carrying
the `redis-url` + `blob-conn` (storage list; the shared MI has no Storage role)
secrets + `REVIEW_COSMOS_*`. **`min_replicas = 0` (scale-to-zero)** — backfill +
auto-reconnect make the WS safe through a cold start, so idle ≈ $1/yr. Un-hashed
SPA assets carry `Cache-Control: no-cache` so a redeploy is actually picked up.
Roll images out-of-band (`az containerapp update --image`); the image is
`ignore_changes`. Config prefix **`REVIEW_`**; mock/local-by-default (Redis +
in-memory signatures). NOTE: several runtime env (`REVIEW_DEVICES_SOURCE=heartbeat`,
`REVIEW_BLOB_CONNECTION_STRING`, catalog container) are set **out-of-band, not yet
in `review.tf`** — drift to reconcile.

**Status:** ✅ **deployed** (`review:v30`, HTTPS, scale-to-zero). Live tap is hot
(cloud resampler deployed). Production SPA should still become a Vite/React build
fronted by Static Web Apps / CDN rather than served through the API.

## Deployed footprint (sizing / cost basis)

Container Apps (Consumption, usgovtexas). Always-on cost = `min` replicas
running 24/7; `max` is the scale ceiling under load. **Hot-path consumers now
scale on CPU utilization 65%, not KEDA redis-streams** (the PEL trigger never
fired on lag — see the 500-sensor findings); tak-publisher still has the
redis-streams rule. Table = LIVE config 2026-06-12 **steady-state** (the
500-sensor test concluded; simulator + webcam-bridge destroyed, mins reverted
via tfvars + targeted apply — the 1k-test values are in `docs/STRESS_TEST_1K.md`).

| App | vCPU | Mem | min | max | notes |
|---|---|---|---|---|---|
| voice-filter | 0.5 | 1Gi | 2 | 6 | REAL Silero VAD (ONNX, ~17 ms/burst); min=2 for the latency tail. App `drone-audio-voice-filter` (renamed from `ast-filter` 2026-06-18); parallel `ast` consumer of `audio_bursts` |
| detector | 1.0 | 2Gi | 2 | 6 | REAL Angels Envy **Triple Oak** (YAMNet+head, 16 kHz, ~27 ms/burst; peak ~1.1Gi; −50 dBFS RMS floor) |
| validator | 0.5 | 1Gi | 2 | 4 | REAL GANON v6p (in-process, 8 kHz, candidates-only; peak ~0.44Gi) |
| ingest | 0.5 | 1Gi | 1 | 5 | HTTPS |
| resampler | 0.5 | 1Gi | 1 | 3 | |
| archiver | 0.5 | 1Gi | 1 | 1 | |
| shaw-bridge | 0.5 | 1Gi | 1 | 1 | |
| review | 0.5 | 1Gi | 0 | 2 | scale-to-zero (reconciled live 2026-06) |
| tak-publisher | 0.25 | 0.5Gi | 1 | 2 | sink=tak → fts:8087 |
| ~~fts / fts-ui~~ | — | — | — | — | **REMOVED 2026-06-13** (FreeTAKServer core + UI deleted; ~−1.75 vCPU / −3.5 GiB off the baseline) |
| tak-receiver | 0.25 | 0.5Gi | 1 | 1 | CoT test receiver (internal TCP 8087 → Redis `cot_received`); replaces FTS for transport testing |
| quarantine-watch | 0.25 | 0.5Gi | 1 | 1 | anomaly watchdog, **ALERT-ONLY** (scans Cosmos+Redis every 300 s, no action); deployed 2026-06-19 |
| admin | 2.0 | 4Gi | 0 | 1 | scale-to-zero; 2/4Gi + max=1 for the Replay tab (GANON batch jobs, in-memory job state) |
| webcam-bridge | — | — | — | — | ⏹ staged off 2026-06-12 (destroyed; `webcam-bridge:v2` in ACR, re-enable via targeted apply) |
| simulator | — | — | — | — | ⏹ staged off 2026-06-12 (500-sensor test concluded; `simulator:staggered-v1` in ACR; 1k runbook `docs/STRESS_TEST_1K.md`) |

Always-on baseline (sum of `min` replicas, drone-audio, simulator off): **~6.5
vCPU + ~13 GiB** (FreeTAKServer pair removed 2026-06-13: −1.75 vCPU / −3.5 GiB;
quarantine-watch added 2026-06-19: +0.25 vCPU / +0.5 GiB). Live: ast 1.0,
detector 2.0, validator 1.0, ingest/resampler/archiver/shaw 0.5 each, tak 0.25,
quarantine-watch 0.25; `review`/`admin` min=0.
(It was ~8.0 vCPU with the now-deleted fts 1.0 + fts-ui 0.75 — the COST_MODEL.md
+ scripts/cost_projection.py figures still cite the 8.0 baseline and should be
refreshed.) The hot-path consumers run min=2 to hold data→detect <1s — the
micro-queue at min=1 produced a >1s tail even on real phone traffic; KEDA never
tripped because low-but-bursty load doesn't build PEL backlog. The
co-tenant `qst` app adds ~0.5 vCPU in the same RG (not counted here). After the
Silero gate + the AE/GANON cascade, **no service is heavy anymore** — all
hot-path models are measured cheap (Silero 0.017, AE 0.054, GANON v6p ~0.04–0.09
vCPU-s/burst), though the 500-run showed real compute lands ~15-25% above the
per-burst estimates. Compute is no longer the cost driver; see
`docs/COST_MODEL.md` (+ `scripts/cost_projection.py`, the single source of truth
for totals + the chart). (During the 500-sensor run the footprint was ~14.75
vCPU +2.0 sim and the reserved-VM crossover was CROSSED — ~$16.7k/yr Gov vs
~$8.3k reserved; at steady state Container Apps wins again. admin /pipeline shows
the live estimate.) **NOTE: if the 10-sensor sim is running, add +2.0 vCPU / ~$60/mo Gov.**

Backing resources (usgovvirginia unless noted):
- **Redis** Standard **C1** (1 GB) — fixed monthly.
- **Cosmos DB** serverless — billed per RU consumed + stored GB (low: TTL'd
  detections + tiny signatures).
- ~~**IoT Hub** S1~~ — **ELIMINATED (decommissioned 2026-06-20).** The management
  plane now rides the existing `ingest` Container App + Cosmos registry, so there is
  **no IoT Hub S1 (~$50/mo Gov) and no DPS cost** — a net infra saving. (Was S1 × 1
  unit, ~400k msgs/day, SoH @ 60 s, ~278 sensors/unit; plus an F1 sim hub. All gone.)
- **Storage** Standard_LRS, Hot + tiered lifecycle (sim→Cold→delete 48h;
  prod→Hot→Cool→Archive) — small, hourly-batched FLAC.
- **ACR** Basic.
- **Log Analytics** — per-GB ingestion of all Container Apps logs (can be a
  non-trivial line item at this app count; trim log verbosity to control).
- Container Apps **environment** (usgovtexas) — no charge itself; apps bill on usage.

Full line-item model + totals: **`docs/COST_MODEL.md`**. In short, apply the **Azure Government** price sheet for each
SKU (Container Apps active vCPU-s + GiB-s, Redis C1, Cosmos
serverless RU + storage, Storage GB + ops, Log Analytics GB — **no IoT Hub line
anymore**). Gov rates differ
from commercial; use the Gov pricing pages, not the public calculator defaults.

### Fleet × time (where the curve bends)

Cost vs **fleet size** and **months in operation**, calibrated to the
`docs/COST_MODEL.md` per-sensor model. **Compute is flat** per fleet (measured
cheap — Silero+AE+Kilo); **archive is the only term that grows with time**
(`prod` kept forever, `Hot→Cool→Archive`). Chart: `Cost_Projection_Azure.svg`
(+ `.png`) — one panel per fleet, three lines (Compute / Archive / Total).
**Second (UNTESTED) scenario** — pre-allocated reserved-VM compute at ≥300
sensors (~$47/vCPU/mo Gov, saves ~11–17%): `Cost_Projection_Azure_PreAllocated.{svg,png}`
+ the "pre-allocated" section in `docs/COST_MODEL.md`. Both charts + tables come
from `scripts/cost_projection.py`.

Recalculated bottom-up **2026-06-13** (`scripts/cost_projection.py`, the source
of truth for this table + the chart) and **validated against the live
deployment** (baseline **8.0 vCPU**; ~~IoT S1×1~~ **IoT Hub removed 2026-06-20 — the
~$50/mo Gov IoT line is gone; refresh the cost model**; Redis C1; Log Analytics
~0.3 GB/day ≈ $30/mo at 10 devices; archive ~0 GB so far). Gov ~list, +25% uplift. The
2026-06-13 baseline correction (4.75 → 8.0 vCPU: FTS pair + hot-path min=2)
adds **~$105/mo Gov flat** to Compute/Total at every fleet size vs the prior
2026-06-07 figures.

| Sensors | Compute/mo (flat) | Archive/mo @12 / @36 | **Total/mo: yr-1 → 3-yr** | Annual yr-1 / yr-3 run-rate |
|--:|--:|--:|--:|--:|
| 10   | $279   | $20 / $45       | **$495 → $520**     | $5.9k / $6.2k |
| 100  | $462   | $185 / $435     | **$963 → $1,213**   | $11.6k / $14.6k |
| 300  | $868   | $550 / $1,310   | **$2,003 → $2,763** | $24.0k / $33.2k |
| 500  | $1,274 | $915 / $2,180   | **$3,042 → $4,307** | $36.5k / $51.7k |
| 1000 | $2,289 | $1,830 / $4,355 | **$5,644 → $8,169** | $67.7k / $98.0k |

Compute = baseline idle (8.0 vCPU ≈ $259/mo Gov) + measured per-sensor (≈0.02 vCPU/sensor); flat in time. (Annual = 12 × that year's monthly run-rate.)
Platform (Redis · Cosmos · ACR · Log Analytics — **IoT Hub removed 2026-06-20**, ~$200–1,500/mo) is the
gap between Total and Compute+Archive. **Archive is the only term that grows with
time** (prod kept forever); it overtakes compute at ≥300 sensors past ~2 yr,
while below ~100 sensors Total is nearly flat. Year-1 annual is *below* 12× the
steady monthly because archive ramps from ~$0. Biggest swing is **Log Analytics
verbosity** (validated low — ~$30/mo — at current load, but per-sensor at scale
is the fuzziest line); the retention lever is `prod_delete_after_days` — cap it
and the archive line flattens, making Total constant.

## Pointers

- GCP reference (read-only): `../drone-audio-sensor`
- **Component repos (all private `jwehlen-cell`):**
  - GANON v4 (independent-modality service): `ganon-v4` (`../ganon-v4`)
  - Kilo Lani (model `.keras` + `kilo_lani.py` inference; used by detector + validator): `kilo-lani`
  - QST client (Keycloak + audio endpoints; used by shaw_bridge): `qst-client`
  - This repo (canonical, scrub-clean history): `drone-audio-sensor-pipeline` (private); retired local-only predecessor: `~/dev/archive/drone-audio-sensor-azure`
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
