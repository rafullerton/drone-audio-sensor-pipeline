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

Verified live 2026-08-11 (apps, images, stream lengths and consumer groups read
from Azure/Redis, not from notes). Two audio SOURCES feed one archive:

```
 phones / simulator / bridges (shaw, webcam)          gov (ENSCO) senders
   │  16 kHz, 5-second FLAC bursts                      │  ZIP per ~5 s burst
   ├── mgmt ──▶ signed HTTPS on ingest (NO IoT Hub):    ▼
   │     /v1/enrollment/* · /v1/soh · /v1/device-config  Blob: govinboundmchmr/inbound
   │                                                     │      (versioned, 30 d soft delete)
   └── data: HTTPS POST ──▶ ingest ──┐   ┌───────────────┴───────────────┐
                                     │   │ gov_receiver = GEO ROUTER     │ blob_finalizer
                                     │   │ (dispatch → Storage Queue     │ (queue-driven, own
                                     │   │  gov-inbound-events →         │  path to the SAME
                                     │   │  gov-worker replicas)         │  ArchivePublisher)
                                     ▼   ▼                               ▼
                    ┌──── Redis: audio_bursts (QUAD, 16k) ────┐   archive + audio_catalog,
                    │  4 PARALLEL consumer groups:            │   plus Redis admit for
   grp "detector"   │  grp "ast"      grp "archiver"  grp "detector-16k"  intervals still inside
        ▼           │      ▼               ▼               ▼        the 30-min live window
   Angels Envy      │  voice_filter    Blob archive    SPECTER (≥16 kHz only)
   (YAMNet 16k,     │  Silero VAD →    (FLAC + Cosmos      │
    −50 dBFS floor) │  voice:<msg_id>   audio_catalog)     ▼
        │ fires     │  SIDECAR, off the hot path    detection_candidates_16k
        ▼           │  ALSO stamps sensors:audio        │ grp "validator-specter"
   detection_candidates  (see Liveness below)           ▼
        │ grp "validator"                          detections_specter  (admin only;
        ▼                                           NOT on `detections` — no TAK double-fire)
   validator = GANON v6p "Phantom"
   (template match + HGB TP/FP gate)
   confirm ──┬──▶ Redis: detections ──▶ tak_publisher ──CoT/TCP──▶ tak_receiver (admin TAK tab)
             │                     └──▶ tracker (Bloodhound fusion)
             └──▶ Cosmos `detections` (per-origin TTL: sim 1 h / prod 1 y) ──▶ admin · QST

 OWA / OCONUS ring (no GANON — direct publish):
   gov_receiver ─▶ audio_bursts_owa ─┬─▶ grp "archiver"        ─▶ archiver-owa (15-min windows)
                                     └─▶ grp "navi-assembler"  ─▶ navi-assembler
                                              (bursts → 150 s windows) ─▶ navi_windows
                                                                            │ grp "navi"
                                                                            ▼
                                                            detector-owa = NAVI (GANON-family)
                                                                            │
                                                            ─▶ detections (DIRECT, validator=navi-direct)
                                                               reaches Cosmos only via admin/mirror.py

 no-GPS stations ─▶ audio_bursts_hold ─▶ grp "archiver"   (stored, never detected)
 phone edge clips ─▶ audio_segments    ─▶ grp "archiver"
```

`detections_kilo`, `audio_bursts_8k` and `audio_bursts_raw` no longer exist, and
there is no `resampler` app — the Kilo/8k comparison path was deleted 2026-07-12.

**Two detection pipelines, routed per site:** a site is **either Quad or OWA**.
Ingest stamps each burst's server-side `site` (`INGEST_DEVICE_MAP`) and routes by
it; `gov_receiver` routes gov stations BY GEOGRAPHY (US incl. HI → quad ring;
OCONUS/water/unknown → OWA ring; no position → hold ring). Phone sites are all
Quad (`INGEST_OWA_SITES` empty).

- **Quad** → `audio_bursts` → Angels Envy → `detection_candidates` → GANON v6p
  "Phantom" → `detections`. Plus the Specter 16 kHz branch.
- **OWA** → `audio_bursts_owa` → **navi-assembler** → `navi_windows` → **Navi**
  → `detections` **direct** (no candidates, no validator stage — GANON-as-validator
  is quad-only). Because nothing validates it, an OWA detection reaches Cosmos
  **only** through `admin/mirror.py`; `MIRROR_VALIDATORS` is the switch that
  decides which direct publishers are visible on the admin Detections page.

**Navi replaced Thrifty on the OWA ring (2026-08-07); Thrifty is retired.** Navi is
GANON-family, not YAMNet, and runs as a MIDDLE-TOOL architecture: the stateless
`detector-owa` no longer reads bursts directly, it consumes pre-assembled 150 s
windows from `navi_windows` that `drone-audio-navi-assembler` builds off the OWA
ring. Verified live 2026-08-11: `detector-owa` on `v7`, fixed at 3 replicas, group
`navi` on `navi_windows`; assembler 1 replica, group `navi-assembler` on
`audio_bursts_owa`. Detection quality is still not production-calibrated.

```
ingest (stamps site) ─┬─ Quad site ─▶ audio_bursts ─▶ AE ─▶ GANON/Phantom ─▶ detections
                      └─ OWA site  ─▶ audio_bursts_owa ─▶ navi-assembler ─▶ navi_windows
                                                              ─▶ Navi ─▶ detections (DIRECT)
gov_receiver ──GEO ROUTER──▶ US (incl. HI) → audio_bursts (QUAD)
                             OCONUS/water/unknown → audio_bursts_owa
                             no GPS fix → audio_bursts_hold (archived, NEVER detected)
                             (auto-creates GOV-* stations; site = group map, else geolocated
                              US state / country / water from lat/lon)
```

### Blob/drop archive redesign — apps deployed, worker mode `disabled`

Repository code now separates the durability adapter from the canonical archive
contract. True streaming bursts continue through Redis and the stream
archiver's durable outbox. A durable Blob/drop ZIP is handled by
`blob_finalizer/`, which bounded-stream-decodes it, sends each retained hour
through the **same** `archiver.publisher.ArchivePublisher`, and admits only
intervals still inside the 30-minute live window to the existing Quad/OWA Redis
rings. Historical audio is archive-only, never a bulk Redis lane. Full-fidelity
ZIP recovery is checksum-verified in a restricted container and retained by
default.

Reader-facing storage does not change: canonical hourly FLAC, immutable
revisions, stable ETag-CAS manifest pointer, manifest/SOH schema, paths, voice
gap semantics, and the existing Cosmos `audio_catalog` document identity and
fields remain exact. Internal source identity, checksum, hour/event progress,
and recovery proof live in a separate `/source_key` Cosmos ledger that normal
readers never consume.

**Cosmos DB `audio_catalog` remains the authoritative way to find audio.** The
source ledger is not a second catalog. In active mode an hour is not complete
until the shared publisher has committed the manifest/revision and the fenced
stable catalog row for that current revision. A catalog failure or stale
revision prevents finalizer completion and queue ACK, so the recoverable source
is retained for retry. This keeps Admin, QST, replay, tier-sync, and other
readers on one current discovery contract.

The runtime is fail-closed across `disabled`, `shadow`, and `active` modes.
Shadow writes only to the protected `audio-shadow` container, has no production
canonical/catalog/SOH write permissions, and **never updates production
Cosmos**. The stream archiver's `blob_source` ACK/skip gate defaults off and
requires an active-finalizer allowlist match plus immutable source identity and
SHA-256; missing/invalid/unknown routing falls back to the universal stream
outbox path.

**Deployment state — verified live 2026-08-11 (the earlier "nothing is
deployed" note is stale):**

| piece | state |
|---|---|
| `drone-audio-blob-finalizer` | EXISTS, min 0 / max 1, KEDA on `blob-finalizer-queue` + `blob-finalizer-live-queue`. **`FINALIZER_MODE=disabled`** — it is not finalizing anything |
| `drone-audio-finalizer-feed` | EXISTS, 1 replica, `FINALIZER_CHANGEFEED_ENABLED=true` on `govinboundmchmr/inbound` → `blob-finalizer-live-jobs` |
| queues | `dronefinalizerqmchmr`: `blob-finalizer-jobs` + `blob-finalizer-live-jobs` |
| ledger | Cosmos `blob_source_ledger` exists (partitioned `/source_key`) |
| deletion | `FINALIZER_DELETE_LANDING_ENABLED=false`, `FINALIZER_RAW_DELETE_ENABLED=false`, empty delete allowlist |
| sources | `FINALIZER_SOURCE_ALLOWLIST_JSON=["gov"]`; `aws-backfill` configured but not allowlisted |

So: the infrastructure and both apps are deployed and the changefeed dispatcher
is running, while the **worker mode is `disabled`** — jobs accumulate and nothing
is finalized. ⚠ **The archival queue is not a backlog metric.** Its depth is
driven by whatever is enqueueing, including the out-of-band
`python -m blob_finalizer.backlog … --apply` recovery CLI, which walks the
landing container **including blob VERSIONS**. Because work identity is
`account/container/name@generation` (ETag or version ID), every retained version
is a DISTINCT job — 30 days of versioning over a container whose current blobs
are ~350 k produced a queue in the tens of millions on 2026-08-10. Read depth
alongside "what is enqueueing right now", never as "how far behind we are".

`Microsoft.EventGrid` registration and role-assignment authority remain external
blockers for the optional push trigger. Operations and rollback are in
[`BLOB_FINALIZER_RUNBOOK.md`](BLOB_FINALIZER_RUNBOOK.md).

**How this differs from `gov_receiver`** (they consume the same landing container
and are easy to confuse):

| | `gov_receiver` | `blob_finalizer` |
|---|---|---|
| optimizes for | detection latency | completeness / durability |
| output | decodes ZIP → `XADD` onto a Redis ring | publishes canonical audio via `ArchivePublisher` |
| archive | falls out downstream, when the archiver consumes the ring | written directly, first |
| Redis | the whole point | only intervals inside the 30-min live window |
| loss mode | ring is MAXLEN-bounded + memory-only — audio not consumed in time is trimmed | ACK only after catalog commit; source retained for retry |
| identity | blob name + TTL'd enqueue mark | `name@generation` in a durable ledger |
| age filter | current arrivals | none — discovers data predating its own deployment |
| routing | geo → quad / OWA / hold ring | none; archive is ring-agnostic |

**Voice/PII gate (Silero VAD) — SIDECAR, not in series; strip at archive:**
producers (ingest, simulator, bridges) write straight to `audio_bursts`. The
**`ast_filter`** service (a Redis consumer group `ast`, may run N replicas) is
just **one of four parallel consumers** of `audio_bursts` (alongside detector /
detector-16k / archiver — the `resampler` group is gone with the Kilo/8k path) —
it scores voice and writes a per-burst verdict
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
anywhere. Verified end-to-end on real Galaxy S8 hardware (GRANITE-004 direct, GRANITE-003
via the GCP gateway; MESO fleet enrolled via the field pending-approval flow).
Enforce is **per-origin** (all phone codeword prefixes MUST sign; token feeders
exempt — see modes). Plan doc:
`docs/DEVICE_SIGNING_ARCHITECTURE_PLAN.local.md` (gitignored, local-only).

**Codewords (whiskey theme; see memory `device-signing-codewords`):**
- **Bonded** — the phone app (signs each burst/SoH with its Android-Keystore P-256 key)
- **Rickhouse** — the enrollment service (`/v1/enrollment/{challenge,register,status,rotate}`)
- **Barrel Proof** — the signed protocol (ES256 compact JWS in `X-Device-JWS`; the signed burst manifest binds the audio via `audio_sha256`)
- **White Dog** — a pending (un-approved) phone in the enrollment review queue (admin **Pending Phones** page)
- **Proofmark** — the device fingerprint (`kid` = base64url(SHA-256(SPKI)))

**Site codewords (device ids NEVER embed the site):** every phone's data-plane id
is `<CODEWORD>-<NNN>`, assigned server-side at enrollment approval. Map (mirrored
in `admin/src/admin/site.py` + `ingest/src/ingest/codewords.py`; both must agree):
**PATRICK**=Patrick · **LEJEUNE**=Camp Lejeune · **BENCH**=R&D (verified against
`ingest/src/ingest/codewords.py` 2026-08-11 — exactly these three). GRANITE,
IRONWOOD, COOPER and MESO are **retired** codewords: they persist on historical
`device_id`s and TAK callsigns but are no longer in the map. Adding a site = one row in both maps + the
codeword prefix in `INGEST_ENFORCE_SIGNED_PREFIXES`. The approval flow claims the
next free `<CODEWORD>-<seq>` scan-forward, checking slots + `audio_catalog` +
Redis heartbeats so a retired number is never reused (`admin/repos/pending.py`).
Non-phone sites: **Honolulu** (gov feed `HNL01`, token-auth) · Shaw's legacy
token-feeder ids are `ARGOS-SH###`.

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
**`INGEST_ENFORCE_SIGNED_PREFIXES=PATRICK-,GRANITE-,LEJEUNE-,MESO-,BENCH-`** (live value, read 2026-08-11 — it carries BOTH the current codewords and the retired ones so historical devices keep signing) (all
phone site codewords; TF default matches) — **phones MUST sign** (401 on
bad/absent, 409 replay, atomic Lua replay path); **token feeders are exempt**
(`ARGOS-SH*` Shaw, webcam, `GOV-*`/`HNL*`) and stay bearer-token-auth. This
per-origin split is what let enforce go live without 403'ing the feeders.
**Signed-fleet devices skip the bearer-token gate entirely** (`_check_auth`
`signed=` exemption, fixed 2026-07-01 — before that every signature-only phone
401'd on bursts; the signature IS the auth for enforced prefixes). Key TTL is
**90 days** (`INGEST_KEY_TTL_S=7776000`, TF default).

**Registry (two-model, Cosmos `drone` DB):** `device_slots` (PK `/device_id` →
active_kid/pending_kid) + `device_keys` (PK `/kid` → public_key_jwk, status,
attestation_level). OTP redemption is an **atomic ETag conditional write** (first
kid wins the slot; same OTP + different kid = incident). Rotation = signed dual-key
handoff (old revoked only after the new confirms). Hot path uses an in-memory
`kid→key` cache (`CachedKeyResolver`); ingest reads Cosmos passwordless via the
shared managed identity. Code: `ingest/{signing,registry,cosmos_registry,verify,enrollment,deps}.py`.

**Relay (opaque):** `tools/gateway/app.py` forwards `X-Device-JWS` in `FORWARD_HEADERS`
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
| `tools/simulator/` | **stress-test rig**: fleet of fake phones; baked Shaw replay clips; **realistic SoH**; signs like a real phone | — → `audio_bursts` (Redis, signed) + signed `/v1/soh` | Python | ⏹ **DISABLED in cloud 2026-07-02** (app deleted; kept in repo, baked clips now tracked via **Git LFS** under `tools/simulator/data/`; re-enable with `-var=simulator_enabled=true`). Was running 10 sensors (`BLANTONS-001..010 @ Buffalo Trace distillery`, Frankfort KY 38.2009/-84.8731 ~140 m, site `Buffalo Trace`, `origin=sim`). **IoT-FREE post-cutover (2026-06-20):** `SIM_MGMT_MODE=local` (no IoT Hub, no twins) and **`SIM_SIGNED=1`** — the sim signs BOTH bursts AND SoH exactly like a real phone (Barrel Proof), with a **status-learn key model** (learns expiry via `/v1/enrollment/status`; no force-rotate on boot). The fleet is ringed around Buffalo Trace **with altitude** (burst field `alt`). **`origin=sim` is the archive-prevention flag** (archiver `SKIP_ORIGINS` defaults include `sim` ⇒ simulated audio is **never archived**); the sim site is shown (admin no longer collapses sim to R&D). **Per-device clip override:** `SIM_AUDIO_SAMPLE_CLIP_DIR_OVERRIDES` (e.g. `BLANTONS-002 → /app/data/sim_shaw_empty_4h`). **Realistic SoH:** each fake phone runs a stateful `DeviceHealth` model (`device.py`) evolving per heartbeat — battery discharges idle / recharges below ~18 %; temp drifts warmer while charging, back to ambient idle; seeded out of phase. SoH fields (`batteryPercent`/`batteryTemperatureDeciC`/`charging`/`networkType`/`wifiRssiDbm`/`cellularRssiDbm`/`sohReportedAtMs`) post via the signed `/v1/soh` endpoint → `sensors:soh` (the admin reads these). `networkType=wifi`; the sim simulates both wifi + cell RSSI so both render. **Historical (pre-cutover, GONE):** the old narrative — `set_charging` C2D / direct-method, `SIM_MGMT_MODE=iothub` + `SIM_MGMT_CONN_JSON`, registering sim phones in the prod hub for visibility, twin reported-properties SoH — is obsolete (no IoT). The 500-sensor `staggered-v1` image stays in ACR for stress tests (1k runbook `docs/STRESS_TEST_1K.md`) |
| `shaw_bridge/` | QST live-pull → ingest (Keycloak client-creds) | QST → ingest | Python | ⏹ **DISABLED/removed 2026-07-02** — the upstream **Argos/QST remote (`qst.project-argos.com`) is permanently DOWN** (pulls fail on DNS resolution); app deleted, count-gated off (empty `qst_client_secret`). Archived Shaw audio in blob storage is a separate, healthy path (written by the archiver, not this). History: was ✅ deployed (`shaw-bridge:argos-v1`, live-pull; **RENAMED 2026-06-20: device ids `ARGOS-SHAW-SH###` → `ARGOS-SH###`** — "SHAW" dropped from the data-plane id (a captured device shouldn't name its site); the **site label keeps "Shaw"** and admin `normalize_site` keys Shaw on the label / `ARGOS-` family. Ingest allowlist owner `ARGOS-SHAW-*` → `ARGOS-SH*` (covers old+new for a no-drop cutover); 33 IoT identities renamed `ARGOS-SHAW-*`→`ARGOS-*`; stale `ARGOS-SHAW-*` Redis heartbeats cleaned. `device_id_for` in `locations.py`. **2026-06-15 clean-WAV fix:** `qst.py fetch_audio` now pulls the EXTERNAL **`/api/v1/audio`** (clean RIFF/WAVE; sample rate from the `fmt` chunk), NOT the internal **`/api/stream/audio`** whose FRAMED binary/JSON frame headers leaked into the PCM as full-scale spikes = the **clicks / vertical lines**. Verified live SH006: stream-as-int16 = 56 spikes (header length fields 257/284 as samples) vs `/api/v1/audio` 0 spikes; post-deploy Shaw bursts all clean. Canonical fix in `jwehlen-cell/qst-client` (`qst.py` gitignored here, staged at build). **Archived pre-fix `prod/ARGOS-SHAW-*` FLAC still carry the clicks — re-backfill pending (Status).** Prior: `SHAW_WINDOW_SECONDS=120` > `POLL=15` for catch-up headroom — window==poll drifted live stations hours behind. **2026-06-13 odd-byte fix:** `qst.py fetch_audio` now trims an odd trailing byte before `np.frombuffer(<i2)` and swallows QST 404 as "no audio" — previously every odd-length QST response crashed the pull, was caught as a generic failure, and the cursor skipped the whole window, silently dropping ~half of every active station's audio. **Closer-to-live (same day):** `SHAW_LAG_SECONDS` 45→**20** (freshest burst ~27 s old vs ~55 s); made lossless by a cursor rule that **waits** (doesn't advance) on a partial sub-burst sliver at QST's frontier — cursor only **skips** on a *confirmed-empty* (404/empty) window, holds on a transient error, advances on real bursts. **Paced emission (`shaw-bridge:paced-v1`):** when caught up to the frontier the bridge now spaces each burst's POST ~`burst_seconds` apart (`PACE_EMISSION`/`PACE_MAX_BURSTS`) instead of dumping a poll's worth at once — bursts ARRIVE one-per-5 s like a phone, so the review/QST **Live** spectrogram renders a smooth stream instead of clumps-with-black-gaps; a backlog > `PACE_MAX_BURSTS` still flushes fast so catch-up is never throttled (trailing poll-wait absorbs the pacing time). Costs ~10 s of edge freshness (~40 s vs 27 s) for smoothness) |
| `tools/webcam_bridge/` | public-webcam live audio → ingest (yt-dlp+ffmpeg decode, 16 kHz) | YouTube → ingest | Python | ⏹ **staged OFF** (stopped 2026-06-12; app destroyed via `webcam_bridge_enabled=false`). Image `webcam-bridge:v2` stays in ACR; re-enable with `-var=webcam_bridge_enabled=true -var=webcam_bridge_image=...` targeted apply (Panama-feeder roster + yt-dlp flags unchanged) |
| `gov_receiver/` | **PERMANENT gov blob→Redis ingress** (blob/SAS path chosen 2026-07-02; A/B done) for a government `zip{json,wav}` feed. **SAS/blob path (production):** polls `govinboundmchmr/inbound` for **any `*.zip`** → download → unzip → 5 s FLAC bursts → device `<src>-SAS`, origin `gov` (archived), then **deletes the blob**. **DIRECT path (retained fallback, unused):** `HTTP POST /gov/upload` → `<src>-RDS`, origin `gov-noarchive` (not archived). Sender writes with a **6-month container write-SAS** (create+write, https, expires 2027-01-02, delivered out-of-band encrypted + separate passphrase); the poller lists/reads/deletes with the **account key**, independent of the SAS | blob `inbound` (+ `POST /gov/upload`) → `audio_bursts` | Python | ✅ **deployed + TF-managed** (`drone-audio-gov-receiver`, **imported into state 2026-07-02**, `ignore_changes=[image,env,secret]` so apply can't revert/destroy it — PR #43). Blob backend (account+container) is **out-of-band, preserve**. `GOV-*`/`HNL*` ids token-auth (signature-exempt). **Poller LIVE 2026-07-03** (`RECV_POLL_ENABLED=1`) after the paused-inspection window — payload fixes: use the feed's `start_time` as `captured_ms`, keep `location.{lat,lon,alt}`. Site **Honolulu**, device `HNL01`, `origin=gov` ⇒ archived. **⚠ 2026-07-08 INCIDENT + FIX (`owa-geo-v3`, rev 0000005):** the `owa-geo-v2` image shipped WITHOUT `geo_site.py` (Dockerfile only COPY'd `receiver.py`) and the poll loop deleted blobs in a `finally` — the sender's **first 19 real packets were downloaded, crashed at routing (`No module named 'geo_site'`), and destroyed unprocessed** (sender must re-send; their stray `azure_test.py`/`sas_token.txt` uploads were reviewed + deleted — their dir-watcher uploads every file in its watched dir). Fixes: Dockerfile copies both modules; `geo_site` import is now **module-level** (missing module = startup crash, not per-packet loss); poll loop **quarantines failed zips under `failed/`** (prefix skipped by the poller) and deletes only after success — a processing bug can never destroy a packet again. **Feed went LIVE later that day** (sender re-streamed; HNL01/Honolulu/quad ingesting cleanly). **`owa-geo-v4` (2026-07-08):** publishes ops stats to Redis **`gov:stats`** (poller heartbeat, zip ok/failed counters, last packet/failure — feeds the admin `/pipeline` "Gov feed" panel) + **`RECV_QUAD_MAXLEN=10000`** fix — the receiver had been XADDing the SHARED quad ring with its OWA-sized `maxlen=2000`, silently trimming the fleet's 10000-cap `audio_bursts` to ~1/5 retention (lowest producer wins); read-only verification 2026-08-08 found dispatcher OWA `RECV_MAXLEN=20000` but the out-of-band producing workers at `10000`, making 10000 the effective ring cap until those workers are aligned |
| `phone/` (codeword **Bonded**) | Android app: **IoT-FREE** signed mgmt + HTTPS audio. Signs each burst (`X-Device-JWS`) + SoH; `EnrollmentProvisioner` (Knox OTP auto-accept OR field no-OTP → Pending Phones approval → adopts `<CODEWORD>-NNN`), `KeyRotator` (rotate + deprovision-detect → re-enroll), `SohUploader` → `/v1/soh`, `ConfigPoller` → `/v1/device-config` (capture on/off, OTA, commands) | — → ingest (signed bursts + signed mgmt endpoints) | Kotlin | ✅ **on real S8s** (GRANITE + MESO fleets). **Current build Gen 3.30** (vc30): 48 kHz native capture + Blackman-sinc anti-alias FIR → /3 decimate to 16 k (`AntiAliasDecimator`); no on-screen start/stop; no site stored on-device. **Prebuilt kits:** `phone/kit/` (debug) + `phone/kit_rel/` (R8-obfuscated, debug-signed interim) — `provision.sh` (install→DO→watch; `--wipe` to reload). **ALWAYS bump versionCode/versionName on any phone code change** (OTA + dashboard depend on it). `AppConfig.iotEnabled=false`, `IotHubManager` gated off. **Capture start/stop is cloud-only via signed `/v1/device-config`** |
| `ingest/` | HTTPS burst receiver + **the management plane** (signed `/v1/enrollment/*`, `/v1/soh`, `/v1/device-config`); **per-device bearer auth** for token feeders + **per-origin signature enforce** for phones; writes one Cosmos `soh_history` doc per verified SoH; **`/v1/mag`** stores magnetometer frames verbatim to blob (no ring) and writes anomaly events to Cosmos `mag_anomalies` — see [Magnetometer](#magnetometer-mag-frames--anomaly-events) | HTTPS → `audio_bursts` (+ `sensors:soh`, Cosmos registry, `soh_history`) | Python/FastAPI | ✅ **deployed REAL-AUTH + Barrel Proof ENFORCE (per-origin)** — `INGEST_ENFORCE_SIGNED_PREFIXES=PATRICK-,GRANITE-,LEJEUNE-,MESO-,BENCH-` (live 2026-08-11; keeps retired codewords so historical devices keep signing — phones MUST sign or 401; signed devices skip the token gate; `ARGOS-SH*`/webcam/`GOV-*` feeders stay token-auth). Verifies `X-Device-JWS` + stamps `signature_verified`/`sensors:keystate`; hosts the enroll/rotate/SoH/config endpoints. `INGEST_REDIS_MAXLEN=10000`. `INGEST_AUTH_TOKENS` + signing env are secrets/out-of-band; prefix + TTL defaults are in TF (`dataplane_variables.tf`) |
| `resampler/` | antialias 16k→8k (soxr), fed only Kilo | — | Python | ⛔ **RETIRED 2026-07-12** with the Kilo/8k path. No `drone-audio-resampler` app; `audio_bursts_8k` does not exist. Code + `resampler.tf` kept with a turnkey redeploy recipe if an 8 kHz branch is ever revived |
| `archiver/` | hourly FLAC blobs + manifest, sim/prod prefix; joins `voice:<msg_id>` for quad audio; segment/hold/OWA inputs bypass that verdict | quad app: `audio_bursts` + `audio_segments` + `audio_bursts_hold`; OWA app: `audio_bursts_owa` → Blob | Python | ✅ **schema-v2 deployed 2026-08-09** at immutable digest `sha256:f6984849cb54229bf90c4449cac7a5cac3358005192df4df8a528e9d0607dbb1`: primary `drone-audio-archiver` rev 31 uses `outbox-quad/`; separate `drone-audio-archiver-owa` rev 10 uses `outbox/`; both have `ARCHIVER_OUTBOX_ENABLED=true`. OWA explicitly has `ARCHIVER_MAIN_BYPASS_VOICE=true`, so stream-local ids cannot join unrelated quad verdicts. Sim and `gov-noarchive` are skipped. |
| `tools/tier_sync/` | reconcile the `audio_catalog` against real blob state — `tier` + `archive_status` + `last_accessed_ms` from ONE flat listing per pass (v2 2026-08-05; catches rehydration Archive→online, which QST's archive-rehydration feature requires) | Blob listing → Cosmos | Python | 🟡 **built (v2), NOT deployed** — deploying it is a QST-rehydration prerequisite (Event Grid alt still blocked: `Microsoft.EventGrid` unregistered, RG-scoped). See "Audio archive — storage & lookup" |
| `detector/` | **Angels Envy** first pass (YAMNet head, 16 kHz, ~27 ms/burst) + **−50 dBFS RMS loudness floor before scoring** (= **Angels Envy Triple Oak**) + seconds-over gate | `audio_bursts` → `detection_candidates` | Python | ✅ **deployed REAL** (`detector:sidecar-v1`, TF 2.21; YAMNet baked offline; Redis-6.0 PEL reclaim). Kilo Lani selectable via `DETECTOR_PRIMARY_MODEL=kilo` (reads `audio_bursts_8k`). ✅ **Triple Oak (−50 dBFS RMS floor) LIVE** since 2026-06-13 (shipped at code defaults `rms_floor=-50`/`model_version=triple-oak`; verified killing quiet-room FPs) — `detector/loudness.py` + `DETECTOR_RMS_FLOOR_DBFS`; see Status |
| `detector/` as **Navi** (OWA) | Separate OWA pipeline, **no GANON validator stage** — publishes **direct to `detections`** (`validator=navi-direct`), so it reaches Cosmos only via `admin/mirror.py`. MIDDLE-TOOL split: the detector is stateless and reads pre-assembled 150 s windows, not raw bursts | `navi_windows` (grp `navi`) → `detections` | Python | ✅ **deployed** — verified live 2026-08-11: `drone-audio-detector-owa` image `v7`, min=max=3. **Replaced Thrifty 2026-08-07; Thrifty is retired** (`MIRROR_VALIDATORS` narrowed to `{navi-direct}`, PR #331). Detection quality still not production-calibrated |
| `navi/` (**navi-assembler**) | Middle tool for the OWA ring: consumes bursts and assembles them into 150 s windows so the detector can stay stateless and horizontally scaled | `audio_bursts_owa` (grp `navi-assembler`) → `navi_windows` | Python | ✅ **deployed** — `drone-audio-navi-assembler`, 1 replica (verified 2026-08-11) |
| `blob_finalizer/` | Durability adapter for audio arriving as an immutable **ZIP in Blob**, not as a Redis burst. Bounded stream-decode → same `archiver.publisher.ArchivePublisher`; admits only still-live intervals to Redis. Per-generation source ledger, checksum-verified raw recovery, proof-gated deletion | Storage Queues → archive + `audio_catalog` (+ limited Redis admit) | Python | ⚠ **apps deployed, `FINALIZER_MODE=disabled`** — `drone-audio-blob-finalizer` (min 0/max 1, KEDA on both queues) and `drone-audio-finalizer-feed` (changefeed → live queue, 1 replica). Nothing is finalized while mode is disabled |
| `validator/` | **GANON v6p "Phantom"** validation (v6 science: template match + RF TP/FP gate, HGB cascade selectable-but-unvalidated; confirms AE candidates); writes Cosmos | `detection_candidates` → `detections` + Cosmos | Python | ✅ **deployed REAL** (`validator:v6p-fused-v1`, rolled 2026-06-12 mid-500-sim, confirms verified live; GANON v6 science + re-ported fused chunk worker + STFT pad-trim — single candidates run **in-process, no pool**; byte-identical detections vs two-pool, label **`Phantom`** (site codeword; `VALIDATOR_GANON_V4_NAME=Phantom` set 2026-07-02, was `ganon-v6p`/`ganon-v6p-cascade`); `VALIDATOR_BACKEND=ganon-v4` env name unchanged; sklearn 1.8.0; `BATCH_COUNT=32` + Redis-6.0 PEL reclaim/sweep — see Status). Kilo + mock selectable |
| **Specter** (`detector-16k` + `validator-specter`) | **parallel 16 kHz detection branch** (deployed 2026-07-02, `infra/terraform/specter.tf`, gated `var.enable_specter` default true): `drone-audio-detector-16k` is a 5th consumer group on `audio_bursts` with **`DETECTOR_MIN_SAMPLE_RATE=16000`** (8 kHz bursts — gov/Shaw — skip it) → `detection_candidates_16k` → `drone-audio-validator-specter` (same GANON cascade config/bank as prod, `VALIDATOR_GANON_V4_NAME=Specter`) → **`detections_specter`** (kept OFF `detections` so tak_publisher never double-fires; admin Detections labels rows Phantom/Specter via `_validator_label`) | `audio_bursts` → `detection_candidates_16k` → `detections_specter` + Cosmos | Python | ✅ **deployed** (`detector:rategate16k-v1` + `validator:reclaim-fast-v1`) |
| `tak_publisher/` | detections → CoT XML → sink | `detections` → drop/file/tak | Python | ✅ **deployed**, **sink=tak → `tak_receiver`** (2026-06-13) — sends CoT over internal TCP to the test receiver (`TAKPUB_TAK_HOST=drone-audio-tak-receiver`); heartbeat/PEL-redelivery/dedup retained. Set `tak_sink=drop` to log-only |
| `tak_receiver/` | **CoT test receiver**: asyncio TCP server, parses newline-delimited CoT from tak_publisher → Redis `cot_received` (shown in admin **TAK** tab). NOT a real TAK server (no relay/EUD mgmt) | TCP 8087 (internal) → Redis `cot_received` | Python | ✅ **deployed** (`tak-receiver:v1`, `tak_receiver.tf`, internal TCP ingress, min=max=1) — replaces the removed FreeTAKServer for transport testing |
| ~~`infra/terraform/fts.tf`~~ | **REMOVED 2026-06-13** — FreeTAKServer core + web UI deleted (apps, `fts.tf`, `fts_proxy/` nginx sidecar, `fts_*` vars, TF state). It was external + open (default admin/password, ephemeral state, broken status widget) and unused (no real TAK client ever connected). tak_publisher reverted to `drop`. | — | — | ❌ **deleted** |
| `admin/` | operator dashboard: Status (two latencies, sub-2 s in ms), **Detections** (browse, `_ts`-windowed), **Availability** (audio coverage Hot/Cool/Archive from `audio_catalog`), **Sensors** (audio liveness + SoH + Barrel Proof key stoplight; stray senders pruned), **Registered** (signing registry), **Pending Phones** (`/pending` — approve/reject enrollments), **Replay** (on-demand GANON over a station's archived audio), **TAK** (received CoT from `tak_receiver` — table + map, transport diagnostic), Users (Entra-only writes); **sites grouping (Patrick · Shaw · R&D)**; auth + site-RBAC | Cosmos (incl. `device_slots`/`device_keys` registry) + Redis (`sensors:soh`/`sensors:keystate`) + Blob | Python/FastAPI | ✅ **deployed** (HTTPS; Detections/Availability/TAK/Pending behind admin auth + site-RBAC; Replay bundles the GANON v6p pkg). **Registered tab → SIGNING REGISTRY (post-cutover):** `ADMIN_DEVICES_SOURCE=registry` — reads `device_slots`/`device_keys` + `sensors:soh` (the IoT-Hub-registry path `ADMIN_DEVICES_SOURCE=iothub` is **DEAD**; IoT Hub deleted). SoH (battery % · temp · charging ⚡ · wifi/cell RSSI) comes from the signed `/v1/soh` writes to `sensors:soh`, not twins. **NEW Pending Phones page (`/pending`):** lists White Dog (un-approved) enrollments → **approve** (bind `kid`→`device_id`) / **reject**; `otp_incident` rows are reject-only. **Sensors tab:** SoH from `sensors:soh` + a **key-validation stoplight** (verified / failed / unsigned) from `sensors:keystate`. (Historical: Registered once read the IoT Hub `registryRead` SAS via `ADMIN_IOTHUB_CONNECTION_STRING` with twin SoH + C2D commands; gone with the cutover.) |
| ~~`review/`~~ | **RETIRED 2026-06-13** — QST-analog operator UI was external + **unauthenticated** (open detection data + audio); deleted. Its **Detections + Availability** views moved into the authenticated `admin/`. Live spectrogram / Multi grid / signatures / time-window audio were NOT ported (removed with the app). Code in git history. | — | — | ❌ **deleted** (app, code, `review.tf`, CI matrix, TF state all removed) |
| `infra/terraform/` | all Azure IaC (one RG/state) | — | Terraform | ✅ **applied** |
| `.github/workflows/` | CI: build/push images to ACR + py compile | — | Actions | ✅ |

**Archiver durability hardening (DEPLOYED 2026-08-09):** the schema-v2 archiver
makes the Blob outbox a repository-declared invariant
(`ARCHIVER_OUTBOX_ENABLED=true` by default and in Terraform). A failed outbox
write or post-write Redis ACK retains the full bounded intake batch, retries every second, and stops
reading new Redis entries until persistence recovers; Blob-dependent flush and
reconciliation are suspended while that only full payload is in memory. Startup
reclaims Redis PEL bodies before the potentially large outbox scan and retries a
failed scan in-process rather than crash-looping; normal SIGTERM defers shutdown
until the failed writes persist. Outbox-mode PEL reclaim runs at
60 s rather than the legacy ~75-minute bucket horizon; an entry already trimmed
from Redis is ACKed only when a readable outbox object proves the same
`(stream,msg_id)` is durable, otherwise its PEL reference remains with a CRITICAL
alert. Proof scans filter LIST metadata first and download only matching blobs.
Hour publication is now transactional: a renewable per-device/hour Blob
lease covers read+merge+publish, audio is an immutable content-addressed FLAC
revision, and one ETag-conditional stable manifest is the commit pointer. A
durable pending record rolls a split upload forward exactly; overlapping
revisions merge under the lease instead of last-writer-wins. The Cosmos catalog
update runs inside the same lease, keeps its stable logical hour id, and stores
the committed revision path, so completion inversion cannot regress it. The SoH
manifest backfill uses If-Match and skips a concurrently changed manifest. Pending
outbox data is never lifecycle-deleted by age (Cool only); only successful,
commit-aware cleanup or an intentional voice-policy discard removes it. Regression coverage includes the reproduced
8,000→16,000-sample split-upload failure and two-replica disjoint updates. This
is a format boundary: the first rollout must stop/drain every pre-v2 archiver
before v2 starts, and rollback after the first v2 commit must use a v2-compatible
image; the old unconditional writer does not honor the lease/manifest pointer.
The OWA app is now Terraform-imported. The targeted live lifecycle rule retains
both exact `audio/outbox/` and `audio/outbox-quad/` prefixes, tiers them to Cool
after one day, and has no Archive or delete action. The first stopped rollout
used the same immutable digest on both apps with no old/new replica overlap.
Acceptance verified a schema-v2 manifest and revision SHA, matching stable
Cosmos catalog transaction/path, commit-aware canary cleanup, and both Redis
consumer groups caught up with zero pending entries.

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
  (`INGEST_ENFORCE_SIGNED_PREFIXES=<all phone codeword prefixes>` → phones must
  be signed; token feeders stay bearer-auth). Admin Registered tab reads the signing registry
  (`ADMIN_DEVICES_SOURCE=registry`). See the IoT-cutover Status entry. (Historical:
  IoT Hub carried device identity/DPS, SoH 60 s, C2D, twin desired/reported; it
  never carried audio — 256 KB cap + 4 KB metering made it wrong for ~100 KB bursts.)
- **Data plane → Redis Streams (memory-only).** `audio_bursts` is the hot path.
  TLS-only Azure Cache for Redis, **no persistence (no AOF/RDB)** — audio never
  lands on disk by design. Streams are length-trimmed count-capped rings
  (`XADD MAXLEN ~`), **no time-based TTL** — entry lifetime = cap ÷ arrival rate.
  Live caps (mirrored in `admin/src/admin/pipeline.py` STREAMS): `audio_bursts`
  **10000** (`INGEST_REDIS_MAXLEN`, verified live 2026-07-02), `audio_bursts_8k`
  2000, `detection_candidates[_16k]` 5000, `detections[_specter]` 10000.
  `audio_bursts` is trimmed by its **producers** — all producer maxlens must
  agree because the lowest wins the trim. The cache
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

**Live ring inventory** (verified 2026-08-11 — length, and the consumer groups
that define who is actually reading):

| stream | ring | groups |
|---|---|---|
| `audio_bursts` | quad, 16 k | `archiver` · `ast` · `detector` · `detector-16k` |
| `audio_bursts_owa` | OWA/OCONUS, MAXLEN **200 000** | `archiver` · `navi-assembler` |
| `audio_bursts_hold` | no-GPS stations — archived, never detected | `archiver` |
| `audio_segments` | phone edge clips (Cask) | `archiver` |
| `navi_windows` | 150 s assembled windows | `navi` |
| `detection_candidates` / `_16k` | AE → validator | `validator` / `validator-specter` |
| `detections` | both pipelines converge here | `cosmos-mirror` · `tak-publisher` · `tracker` |
| `detections_specter` | admin-only 16 k branch | *(no consumer group)* |

`audio_bursts_8k`, `detection_candidates_8k`, `detections_kilo` and
`audio_bursts_raw` **no longer exist**. A stream with no group is written but not
consumed — `detections_specter` is read by the admin page querying Cosmos, not by
a worker.

`detection_candidates` (+ the Specter
twin `detection_candidates_16k`): burst fields +
`ae_drone_score/ae_peak/ae_seconds_over/ae_over_count` + `audio`.
`detections` (+ the Specter twin `detections_specter`; lightweight, no audio):
`detection_id, device_id, captured_ms,
received_ms, site, lat, lon, model_name, model_version, ae_*, validator,
ganon_correlation, confirmed, confirmed_ms`. `validator` is `Phantom` (prod 8k
path) or `Specter` (16k branch) — set via `VALIDATOR_GANON_V4_NAME`; the admin
`_validator_label` filter maps legacy `ganon*` values to Phantom.
(`ganon_correlation`/`ganon_detail`
are **legacy field names** kept for schema compat — they carry the active
validator's score; admin reads `kilo_correlation` OR `ganon_correlation`.)

**Edge-detection plane (Stillhouse, server side BUILT 2026-07-09, uncommitted):**
two new ingest paths that **bypass the cascade** — for the on-phone detector
(`stillhouse/`, the app that runs GANON/Specter on-device). `POST /v1/detections`
verifies a signed detection JWS (same Barrel Proof path as `/v1/soh`) and writes
to the `detections` stream (→ tak_publisher → TAK, `validator=Cask`) + best-effort
Cosmos `detections` mirror (one evolving doc per `event_id`;
detection/still_active/cleared kinds). `POST /v1/segments` accepts pre-vetted
event audio (same signed contract as `/v1/bursts`) → the new **`audio_segments`**
ring — a stream **NOTHING but the archiver consumes** (bypass-by-construction: no
detector/Specter/resampler/voice), tagged `bypass_voice=1`. The archiver reads it
as a 2nd stream (`SEGMENTS_STREAM` env, **off by default** so the image is a no-op
until enabled) and archives it verbatim with voice-strip disabled; segment buckets
key on `bypass_voice` and ack to the segments group (reclaim covers both rings so
no PEL leak). Code: `ingest/{detections.py,app.py,redis_sink.py,config.py,deps.py}`,
`archiver/{consumer,batcher,packager,main,config}.py`. Not deployed; not committed.
Admin shows two latencies to `confirmed_ms`: **Sensor→Detect** (`captured_ms`,
device clock, skew-clamped) and **Data→Detect** (`received_ms`, skew-free in-cloud).
In current production the **Data→Detect average is sub-second — ~0.65 s mean, p95
~0.74 s** (measured last-2h live): data entering the pipeline to a confirmed
detection delivered to the warfighter (TAK) in **under one second**.

## Adding an audio feeder (the generic pattern)

Any audio source — a phone, an SDR, a pull API, a public webcam, a file replay —
becomes a sensor by doing exactly one thing: **POST 5-second FLAC bursts to the
`ingest` HTTP endpoint** with the burst headers. ingest XADDs to
`audio_bursts`, and from there the burst is indistinguishable from a phone's:
`audio_bursts` → resampler/archiver/detector (+ the parallel voice gate) →
validator → TAK + Cosmos. You write *only* the source→bursts adapter; the whole
cascade is reused.
Two reference feeders to copy: **`shaw_bridge/`** (pull API: QST windows) and
**`tools/webcam_bridge/`** (live stream: yt-dlp→ffmpeg). For a **phone fleet** the
pattern is instead a **middle-man relay** in the phones' own cloud — reference
impl **`tools/gateway/`** (FastAPI, async-accept + warm keep-alive pool to `ingest`,
deploy-anywhere; **not in this repo's TF/CI**). It speaks the same `/v1/bursts`
contract, holds the single `PREFIX-*` pipeline token (phones keep their own
revocable inbound tokens), and runs on a 0.25–0.5 vCPU / 256–512 MB container.
See `tools/gateway/README.md` (config + sizing + latency). **Live UAT instance
(2026-06-19):** deployed to **ArgosUAT GCP** (Cloud Run `burst-gateway`,
us-central1, `https://burst-gateway-895207822840.us-central1.run.app`) **funneling
GRANITE-003** — its ingest URL (served via the signed `/v1/device-config`)
points at the Cloud Run URL;
the gateway holds the **`GRANITE-*` upstream** token and forwards to Azure
ingest opaquely (incl. `X-Device-JWS`). Verified: gateway `/metrics`
forwarded==received, `rejected_upstream==0`.
Tokens live in Cloud Run env (UAT; Secret Manager for prod). Revert path:
repoint the served ingest URL back to Azure ingest.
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
   `tools/webcam_bridge/.../ingest_client.py` verbatim (it sends the bearer when
   `INGEST_TOKEN` is set). A 2xx = XADDed; 401 = bad/no token; 403 = token valid
   but not for that `x-device-id`.

3. **Pick an `origin` tag** for the fleet (`device`/`sim`/`argos`/`webcam`/`gov`
   exist). Non-`sim` origins get the prod 1-year Cosmos TTL; use `sim` if you
   want detections to self-expire in ~1 h (and never be archived).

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
- **The validator runs the GANON science from its own repo.** Stage 2's model
  code lives in `jwehlen-cell/ganon-v4` and is **staged into the `validator/`
  service at build** (`ganon_v4_pkg`, gitignored — `scripts/stage_components.sh`):
  the deployed `validator/` Container App consumes `detection_candidates`, runs
  GANON v6p (8 kHz matcher, `VALIDATOR_BACKEND=ganon-v4` env name kept for
  compat), emits confirmed `detections` + Cosmos. **Kilo Lani** (the Argos
  spectrogram CNN) is the **selectable alternate** (own repo
  `kilo-lani`), NOT the production validator — as a validator it's a *more
  correlated* CNN-on-CNN second opinion and false-fired on phone ambient (scored
  0.49-0.94) where Ganon cleanly rejects.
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
  ~48h** (cost proof, no spend); `prod/` → Hot→Cool(1d)→Archive after **60d
  since last read**. Hourly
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

## Liveness & coverage — how the admin answers "is data flowing?"

Two independent signals, routinely confused. A sensor can report SoH perfectly
while delivering no audio (the capture-death signature), and vice versa.

**1. `sensors:audio` — audio DELIVERY.** A Redis hash, one field per `device_id`:
`{last_ms, recv_ms, site, origin, sample_rate, lat, lon, alt, ring}`. It carries
**two clocks, and they answer different questions**:

- **`recv_ms`** — when the burst REACHED us → **liveness**. Judge "is it
  delivering?" on this.
- **`last_ms`** — when the audio was CAPTURED → **currency**. Show as lag; never
  as the verdict.

Batch/pull feeds (gov blob, Shaw) deliver constantly while capture time trails by
hours, so judging liveness on `last_ms` reports a healthy station as dark. That
bug shipped: the SOH page used `last_ms` against a hardcoded 900 s while the
Sensors page used `recv_ms`, so one gov station read `online` and `NO AUDIO`
simultaneously (fixed PR #369 — both now share `sensors.audio_ages()`, threshold
from `STALE_OFFLINE_SECONDS`).

⚠ **Nothing writes this hash as its actual job** — it is a side effect of two
unrelated services, which is the trap:

| ring | stamper |
|---|---|
| quad / phones | **`ast_filter` (voice_filter)**, while scoring `audio_bursts` |
| gov OWA + hold | **`gov_receiver`**, inline (the voice sidecar only covers quad) |
| — | `blob_finalizer/latest_state.py`, when that component is enabled |

So if `voice_filter` dies, **the entire phone fleet reads NO AUDIO while audio is
flowing perfectly.** Check the stamper before believing the badge.

**2. Cosmos `audio_catalog` — archive COVERAGE**, behind `/availability`. One doc
per archived window. Semantics that bite:

- `hour` is `YYYY/MM/DD/HH` **or** `YYYY/MM/DD/HH-MMSS` since the 15-minute
  cutover (2026-08-07). Anything treating it as a fixed-width hour key silently
  drops every sub-hour window. Parse via `catalog.split_hour` / `split_window`.
- Coverage is real audio duration (`duration_s`), never a row count — one row
  stopped meaning one hour at that cutover.
- A window is archived only after it CLOSES and flushes, so the newest audio is
  always ≥ one window + flush grace old on a healthy sensor. `/availability`
  encodes that as three states — `not yet` (still open), `pending` (closed,
  inside the grace), `MISSING` (closed, grace passed) — measured from the real
  clock and allowed past 60 min so an hour boundary does not flip a fresh slot to
  an outage.
- `window_bounds()` is the single definition of the selected window, shared by the
  grid and the sensor picker so they cannot disagree about what it contains.
- ⚠ `SELECT DISTINCT c.device_id, c.site` is distinct on the **pair**, so a sensor
  whose site label changed returns once per label (live: 253 rows for 190
  sensors). Deduplicate before showing it. Cosmos also rejects a cross-partition
  `MAX()` per group (*"only supports 'VALUE &lt;AggregateFunc&gt;'"*), so
  "newest label wins" is not available cheaply.
- ⚠ A display list must never double as an authorization check. The availability
  picker's window filter is display-only; RBAC still tests the full allowed set,
  or moving the window would 404 a sensor the user may legitimately see.

## Audio archive — storage & lookup

The archiver publishes one committed audio generation at a time and indexes it
three ways so you can always answer "what audio do we have, and is it online?"
**without walking the blob store or paying Archive rehydration**.

**Blob layout** (container `audio`):
```
prod/<device>/<YYYY>/<MM>/<DD>/<HH>.flac                 # legacy schema-v1 AUDIO
sim/<device>/<YYYY>/<MM>/<DD>/<HH>.flac                  # legacy schema-v1 AUDIO
prod/<device>/<YYYY>/<MM>/<DD>/<HH>.revisions/<sha>.flac # schema-v2 immutable AUDIO
sim/<device>/<YYYY>/<MM>/<DD>/<HH>.revisions/<sha>.flac  # schema-v2 immutable AUDIO
manifests/<prefix>/<device>/<...>/<HH>.manifest.json     # stable commit pointer — Cool, NEVER archived
```
Schema v2 is live on both archiver apps as of 2026-08-09. Its manifest is the
atomic commit record: readers resolve the exact immutable FLAC
named in `_archive_commit.audio_blob`; a missing manifest means a legacy FLAC
has no commit proof and is never used as merge input. The manifest lives under
a **separate `manifests/` prefix** with its own
lifecycle rule (`manifests-cool-keep-online`): tier to Cool at 1 day but **no
archive, no delete**. This is deliberate — the audio's `prod/` archive rule can't
exclude a blob by suffix, so a sibling `prod/.../HH.manifest.json` would tier to
Archive with the FLAC and need rehydration to read. Keeping manifests on their
own prefix keeps per-hour metadata permanently online (they're ~1 KB each).

**Three lookup mechanisms** (content stays the blob's job; only Cosmos is the
normal authoritative discovery index):

1. **Cosmos `audio_catalog`** (**authoritative discovery**) — the archiver
   upserts one small doc per
   device-hour: stable logical `id = <container>/<prefix>/<device>/<hour>.flac`,
   partition `/device_id`, with `hour_key` (`YYYYMMDDHH`), `blob_path`, `size_bytes`,
   `duration_s`, `burst_count`, `first/last_captured_ms`, `site`,
   `tier_at_write`, `tier`, `written_at_ms`. "What do we have for device X in
   window Y" is a single-partition range query on `hour_key` — milliseconds, no
   blob I/O. Under schema v2, `blob_path` is the committed immutable revision
   while `catalog_id_path` preserves that stable logical id, so reopening an
   hour updates one row instead of creating one row per revision. No container
   `default_ttl`; sim docs carry a per-doc `ttl` so they
   expire with their ~48h blobs. Writer reuses the shared identity's
   account-scoped Cosmos Data Contributor role.
2. **Blob index tags** (physical-recovery diagnostic, not a catalog
   replacement) — schema-v2 revisions are
   tagged `origin / device / day / site / archive_sha`. `Find Blobs by Tags`
   discovers physical revisions across **any tier incl. Archive** with **no
   rehydration**. Failed and superseded immutable candidates are retained, so
   the authoritative stable manifest must be checked: its
   `_archive_commit.audio_sha256` equals the committed revision's
   `archive_sha`. (Index tags remain readable on already-archived blobs.)
3. **Sibling manifest JSON** — the auditable per-burst detail (seq/timestamp/
   samples), online via the `manifests/` prefix.

**Availability (online vs needs-rehydration), fastest first:**
- **Catalog `tier` field**, kept exact by the **`tier_sync`** reconciler (see
  below) — the intended source of truth. The stored field drifts on its own —
  it's set at write time, so live segments written Hot still read `Hot` after
  the lifecycle ages them (live probe 2026-08-05: ~34k of ~39k docs carried a
  wrong tier, ~21k of them claiming Cool/Hot for blobs actually in Archive).
- **Derive from age — zero I/O — BROKEN since Aug 2026.** Tier WAS a pure
  function of `written_at_ms` + the old fixed policy; the Cool→Archive leg is
  now **60 days after last ACCESS** (last-access tracking enabled Aug 2026),
  which `written_at_ms` cannot see. Historical fallback only.
- **Native** `Find Blobs by Tags` / `List Blobs` — no rehydration, but O(n);
  the rebuild/audit path, not the hot path. (One flat listing per pass is
  exactly how tier_sync v2 reconciles — cheap at ~56k blobs.)

**`tier_sync` (catalog accuracy) — BUILT (v2 2026-08-05), NOT YET DEPLOYED.**
Keeps the catalog in step with real blob state after lifecycle moves
(Hot→Cool→Archive) AND rehydration (Archive→online — QST's archive-rehydration
feature re-tiers blobs in place and needs this sync deployed to flip docs back
to playable). v2 reconciles the whole catalog every pass from one flat blob
listing (v1 read per-doc blob properties and skipped Archive-stored docs, so it
could never observe a rehydration) and, besides `tier` (+`tier_synced_at_ms`),
mirrors `archive_status` (rehydrate-pending-to-*, removed on completion) and
`last_accessed_ms` (feeds "re-archives in ~N days" countdowns) into each doc.
First pass heals the accumulated ~34k-doc backlog (rate-capped,
`TIERSYNC_PATCH_RATE`); the companion one-time migration
`scripts/migrate_catalog_blob_paths.py` re-keys the ~21k legacy shaw_backfill
docs whose `blob_path` lacks the `audio/` prefix (tier_sync resolves them
meanwhile). Deployed as a small always-on Container App reconciling hourly
(`tier_sync.tf`, 0.25 vCPU, `TIERSYNC_RECONCILE_INTERVAL`). **Why polling, not
events:** the cleaner design is Event Grid `Microsoft.Storage.BlobTierChanged`
→ queue → patch, but **`Microsoft.EventGrid` is NotRegistered on the MCHMR
subscription and the RG-scoped account (`joe@mchmr.us`) can't register a
provider** (`register/action` denied at subscription scope). Ship decision
still open: (a) the hourly reconciler as-is (works under RG-scope; needs the
image built + `terraform apply` + roll), or (b) a subscription admin registers
`Microsoft.EventGrid` for the real-time path. Until one ships, **no cheap
source of tier truth exists** — the stored `tier` is write-time-only and
age-derivation broke with the access-based policy — so downstream consumers
(QST inventory tiers, QST rehydration) stay degraded/dark.

**Key fact:** in Azure, blob **metadata/properties/tags are readable on
Archive-tier blobs with no rehydration** — only downloading the FLAC *content*
triggers rehydration (hours + per-GB fee). So every "what / where / which tier"
question is a cheap transaction op or a Cosmos query; Archive retrieval is only
ever paid when you deliberately pull audio back for re-processing.

## Magnetometer (`mag/` frames + anomaly events)

Gauger/Bonded devices sample a 3-axis magnetometer at 50 Hz and POST one frame
per SoH heartbeat to **`/v1/mag`**. Live since 2026-08-13; ~23 frames/min across
~25 devices.

**Path:** device → `/v1/mag` → blob. **There is deliberately no Redis ring** —
7.6 KB × 25 frames/min is not worth buffering, and the archiver could not drain
it anyway (`packager.py::_decode` decodes to int16 **mono**, which would collapse
x/y/z).

    mag/<SENSOR>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.flac|.gz   body, VERBATIM
    mag/<SENSOR>/<YYYY>/<MM>/<DD>/<HH>-<MMSS>.json       signed manifest

* **Body is never transcoded.** The JWS manifest is bound to it by hash, so
  re-encoding ends its provenance at the ingest boundary. Both codecs are
  PERMANENT: `mag-i16-flac` (planar) and `mag-i16-gz` (interleaved — the runtime
  fallback a handset emits when its MediaCodec encoder faults). Dispatch on
  `codec`, never sniff content.
* **The manifest is mandatory** — the body alone is undecodable. Needs `codec`,
  `layout`, `samples` (PER AXIS; total int16 = samples×3), `scale`, and above all
  `sample_rate`: a FLAC header may DECLARE 8000 when the truth is 50, wrong by
  160×. Real bodies also declare an UNKNOWN total-sample count (STREAMINFO = 0 →
  libsndfile reports INT64_MAX), so a naive `sf.read` raises "array is too big";
  patch the manifest's count into STREAMINFO on a COPY first.
* **Filed under the SENSOR, not the reporting monitor** (`a216260`). A Gauger is
  bolted to a gov station and measures *that station's* environment, so
  BENCH-043's frames belong to GW0F4. Precedence: `sensors:pairing` (co-location)
  → `KNOWN_KIT` → the monitor id. Manifests keep `monitor_id` + `mag_source`.
* **Cadence is ~61.66 s, not 60** — and it is stable, not drifting.
  `DELIVERY_SECONDS_DEFAULT = 60` but `drainFrame()` takes "everything buffered
  so far", so frame length equals the actual heartbeat period, and the heartbeat
  is a sleep-then-work loop. Frames are CONTIGUOUS: median inter-frame gap 21 ms,
  zero overlaps over 576 consecutive pairs. `duration_ms` is exactly
  `(samples-1)/50×1000` — trust it over any nominal.

**Anomaly events → Cosmos `mag_anomalies` (COSMOS ONLY).** A ferrous mass passing
a station perturbs the field; subtracting a rolling-median baseline leaves the
perturbation, and each contiguous run above the noise floor is one event:
`{device_id (pk), monitor_id, site_norm, org, start_ms, duration_ms, peak_ut,
azimuth_deg, azimuth_alt_deg, ambiguous, north, threshold_ut}`. `id =
"{sensor}:{start_ms}"` so a replayed frame upserts instead of duplicating.
Detection runs inline in `/v1/mag`, off the event loop, strictly best-effort —
the device has no spool and no retry, so failing that request loses the frame
permanently.

* **Azimuth is MAGNETIC**, not true (no declination model; a wrong correction is
  worse than a labelled raw one). A dipole gives an **axis**, not a direction, so
  both ends are carried and `ambiguous` is always true. North comes from the
  field itself — nothing reports a device heading.
* **Finds things that PASS.** An excursion longer than half the baseline window
  is absorbed by its own median. Arguably right: a mass that parks IS the new
  ambient.

**Three gates, all earned from live data — a frame can look perfectly healthy and
be unusable:**

| gate | device | why it fools everything else |
|---|---|---|
| `railed` | **EP0EA** (BENCH-045) | all 3 axes pinned at the int16 limit; \|B\| = 567.55 = √3×327.67 is the rail magnitude, not a field. Reports `dropped_samples 0`, `observed_hz 50`, manifest verifies, FLAC decodes. Constant samples ⇒ ZERO residual ⇒ an ungated detector reports a beautifully quiet site forever |
| `frozen` | — | an axis that never moves one count (driver stuck mid-scale) passes a rail-only test |
| `gapped` | **EJ0E0, EP0F9, BENCH-018** | missed drains ⇒ 17–29 min frames capped at the ring (`samples=30000` exactly, `dropped_samples` in the thousands). `observed_hz` 17–30 here is DERIVED — "the drain was late and the middle was lost", NOT a slow sensor. Samples aren't evenly spaced, so placing sample *i* at `t0 + i/rate` misplaces points by up to ~18 min |

**A large offset is NOT a fault.** EP0E5 (69.9 µT) and GW0DD (87.2 µT) sit above
Earth's 25–65 µT from hard-iron distortion near ferrous mounting and vary
normally — working sensors that must keep detecting.

Admin surfaces frames + bearings at `/magnetometer` (`admin/repos/mag.py`), which
carries its own `field_health` for the same railed/frozen cases.

## Conventions

- **Model names:** every model gets a cool name. Voice gate = **Silero VAD**.
  First-pass detector = **Angels Envy (AE)** (YAMNet head; deployed) — the build
  with the −50 dBFS pre-scoring RMS loudness floor is **Angels Envy Triple Oak**
  (`model_version=triple-oak`; floor-less predecessor was `clean`). The
  **validator** (stage 2) is **GANON v6p** (independent-modality template matcher
  + TP/FP gate, from **`jwehlen-cell/ganon-v4`**, staged into `validator/` as
  `ganon_v4_pkg`) — labeled **Phantom** on the prod 8k-capable path and
  **Specter** on the parallel 16k branch. **Kilo Lani** (spectrogram CNN,
  **`jwehlen-cell/kilo-lani`**) is the *selectable alternate* detector/validator,
  not production. The **QST** client lives in **`jwehlen-cell/qst-client`**.
- **`origin` tag** on every burst (no IoT twin anymore — IoT Hub gone; for phones
  ingest stamps site+origin server-side from the device id, see Gen 3.20): `device`
  (phones), `sim` (simulator), `argos` (Shaw bridge), `webcam` (public-webcam bridge
  — now set to `sim` via `WEBCAM_ORIGIN=sim`, treated as R&D test gear),
  `gov-noarchive` (gov_receiver RDS path). Simulator/sim data is tagged `sim`
  end-to-end (stream field, `sim/` blob prefix, short Cosmos TTL) for the cheap
  self-deleting lifecycle; other (non-skip) origins get the prod TTL.
- **Sites (admin only).** The raw `site` field is a per-device label, so the
  "sites" grouping is recreated at read time in the admin (`admin/site.py`),
  keyed on the device-id **codeword** + site label: PATRICK→`Patrick` (and the retired GRANITE→`Patrick`),
  IRONWOOD/`ARGOS-SH*`→`Shaw`, COOPER/`BLANTONS`→`Buffalo Trace`,
  MESO→`Camp Lejeune`, BENCH/webcam→`R&D`, `HNL*`/group HI→`Honolulu`. Site is
  stamped **server-side** at ingest (from the registry slot / `INGEST_DEVICE_MAP`);
  phones never send or store it. The Sensors page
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
  ducked level + made a drone read as voice), fallback to MIC. **Anti-aliased
  16 kHz (Gen 3.30):** `AudioFrameProducer` captures at **48 kHz native**, runs a
  Blackman-windowed-sinc FIR (`AntiAliasDecimator`, cutoff 7400 Hz) and decimates
  /3 to 16 k — fixes aliasing in the 6.5–8 kHz band that direct 16 k open showed;
  falls back to direct 16 k if the native rate won't open. (Colleague pushback
  that AudioFlinger already resamples cleanly is unresolved — needs the on-device
  A/B; see Status.) **`TimeSync`**
  corrects `captured_ms` on a WiFi-only fleet: WiFi-only phones get no cellular
  NITZ so the RTC drifts seconds; an hourly SNTP query (WiFi only; on cellular
  trust the system clock) provides a monotonic-based corrected `nowMs()`.
  **TLS-only audio:** ingest ingress is
  `allowInsecure=false`, manifest `usesCleartextTraffic="false"`, and
  `AudioUploader` refuses a non-`https` `ingestUrl` (a mis-provisioned `http://`
  URL can't leak the first request). **OTA:** per-device blob + 7-day SAS via
  `scripts/ota_push.py`; **build the SAS URL by hand (`…/apks/app-X.apk?<token>`),
  never `az --full-uri`** (`%2F`-encodes the path → 400); a failed versionCode is
  burned (anti-loop guard) — bump past it. Install is silent
  on a Device-Owner phone, else operator-confirmed.
- **Remote self-recovery.** The fleet is unattended for **months** and must
  self-heal after an unexpected outage
  (solar panel snows over → wind clears it → cold boot, no human).
  The durable anchor is the
  device's **signing key + the Cosmos registry**.
  A dark device wakes → `ConfigPoller` pulls the signed `/v1/device-config` (current
  `ingest_url`/capture state/etc.) and `KeyRotator` rotates its key via
  `/v1/enrollment/*` if expiry is near. Re-enrolling with a fresh
  OTP regenerates the key, so the anchor is recoverable even if the key is lost;
  if the server deprovisions the device (404×2 on `/v1/enrollment/status`), the
  phone resets identity and re-files as pending automatically. Runbook:
  [docs/SENSOR_SECURITY_RUNBOOK.md](docs/SENSOR_SECURITY_RUNBOOK.md) → *Remote recovery*.
- **OTA kiosk self-heal (Gen 3.19+).** A `PackageInstaller` self-update kills the
  process and tears down the lock-task (kiosk); `BootReceiver` only restarts the
  *service*, not the kiosk Activity — so pre-3.19 an OTA dropped the phone out of
  kiosk until a human recovered it. Fix: `PackageReplacedReceiver` (manifest
  `MY_PACKAGE_REPLACED`,
  `exported=false`) re-asserts `KioskController.applyKioskPolicies()`, restarts
  `AudioCaptureService`, and relaunches `MainActivity` (NEW_TASK → onResume
  re-enters lock task; Device-Owner/persistent-HOME apps are exempt from
  background-activity-launch limits). **Every OTA from Gen 3.19 onward self-heals
  kiosk with no touch** (verified live on both GRANITE phones).
- **Identity obfuscation (Gen 3.20+).** Reduce what a
  captured/inspected phone (and its kiosk screen) reveals. **(a)** Kiosk screen
  never shows the ingest endpoint URI (the hostname is telling — mission/Azure-Gov);
  only the device name shows. **(b)** Phone sends no `x-site`/`x-origin` headers
  and **stores no site at all** — site + origin are SERVER info, stamped by
  ingest from the device id (registry slot / `INGEST_DEVICE_MAP`). **(c)**
  **Codeword device id:** the data-plane id everywhere (x-device-id, kiosk
  display, Cosmos, registry) is the opaque `<CODEWORD>-NNN` (see the site-codeword
  map above) — a captured phone reveals no site/mission. The device id is
  assigned server-side at enrollment approval and adopted by the phone via
  `/v1/enrollment/status`; nothing site-related is baked into the build. (The
  2026-06-19 PATRICK→GRANITE rename + `ADMIN_DEVICE_ALIAS` transition shim and
  the IoT-identity rename runbook are historical — IoT Hub is gone and new
  devices are born with codeword ids; recover the runbook from git history if a
  site rename ever needs it.)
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
  returns. **(2) Start/Stop:** capture is **cloud-only** via the signed
  `/v1/device-config` capture flag (`ConfigPoller`) — the on-screen Start/Stop
  buttons were removed entirely in Gen 3.30 (were DO-hidden since 3.22).
- **Cert-pinning is per-host (Gen 3.23+).** `AudioUploader` pins the DigiCert CA
  **only for `*.azurecontainerapps.us`** hosts; any other host (a gateway relay,
  e.g. Cloud Run's Google Trust Services cert) gets standard system-trust TLS —
  still encrypted + validated, and the gateway→ingest leg is separately
  TLS-validated. The HTTP client is cached **per-host** so an ingest-URL repoint
  rebuilds it with the right policy. (A global DigiCert pin had bricked
  gateway-funneled uploads.) Tradeoff: the phone→gateway leg is system-trust, not
  pinned; pinning a specific gateway's CA is optional future hardening.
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
  disableOthers=true)` + `reconnect`. API 29+ keeps the suggestion path.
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
  - **Obfuscation without the release key (`-PdebugSign`, kit_rel):** the release
    buildType signed with the **shared debug key** gives an R8-obfuscated,
    non-debuggable APK that still OTAs over debug-signed installs — this is what
    `phone/kit_rel/` ships (interim until real release signing / Knox). The true
    release key ≠ debug key, so a release-signed build ships by **fresh
    reinstall** only (best timed with the Knox rollout). R8 builds need
    **on-device smoke-test** before field use (reflective paths fail only at
    runtime); `kit_rel/provision.sh` gates on that warning.
  - **On-disk audit (2026-06-19, still true):** secrets encrypted at rest
    (`EncryptedSharedPreferences` AES256; signing key in hardware
    Keystore/StrongBox); only plaintext item is the non-secret `device_id`
    (in every burst header anyway). Whole disk-write surface = encrypted config
    store + device_id + transient OTA APK; **no audio, no DB, no external
    storage** (audio is memory-only → HTTPS).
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
  `positive-inject` for injected drones. WAVs in `tools/simulator/data/sim_clips/` are
  tracked via Git LFS (large); `tools/simulator/data/sim_positives/` clips are baked in.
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
signing registry + `soh_history`), a Container Apps environment, and all apps —
`ingest` (HTTPS,
also hosts the signed management endpoints), `detector`/`validator`/
`tak_publisher` (internal; live scalers are now **CPU 65%** on the hot-path
consumers — redis-streams PEL never fired on lag; tak-publisher keeps it),
the Specter pair (`specter.tf`), `admin` (HTTPS), and the count-gated test rigs. Flow:

```bash
export ARM_ENVIRONMENT=usgovernment ARM_SUBSCRIPTION_ID=90801063-ff19-42e4-ac07-e840b1368264
cd infra/terraform && terraform init
terraform apply -var-file=mchmr.auto.tfvars                  # placeholder images
ACR=droneaudioacrmchmr
for s in ingest detector validator tak_publisher admin; do az acr build -r $ACR -t $s:v1 ../../$s; done
# Roll real images. Most apps ignore image+env (archiver env is the exception), so
# update them OUT OF BAND rather than via -var (TF won't push image changes):
for a in ingest detector validator tak-publisher admin; do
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
- **tools/simulator/shaw_bridge** are pinned `min=max=1` (each is a single process
  driving the whole fleet/roster; scaling would duplicate it). Shaw bridge is
  `count`-gated on `qst_client_secret` — pass QST creds at apply (see Pointers).

**Terraform apply discipline (read before any apply):**
- **Option A drift policy (2026-07-02; archiver exception 2026-08-08):** most
  container apps have `lifecycle.ignore_changes` for **image and env**, both
  managed out-of-band. Both primary and OWA archivers ignore **image only**;
  Terraform owns their complete env so outbox/source-stream drift is visible
  and reconciled. The live OWA app was imported into its new resource on
  2026-08-09; retain the idempotent import guard for restored/new state.
  For the remaining apps, keep TF **variable defaults equal to production
  truth** anyway (they seed any recreate; e.g. `validator_backend=ganon-v4`,
  `admin_require_auth=true`, `enable_specter=true`, `gov_poll_enabled=true`).
- **Still prefer targeted applies** (`terraform apply
  -target=azurerm_container_app.<x> -var=...`). A **full** plan without the
  apply-time vars shows false **destroys** on count-gated apps — notably
  `quarantine_watch_enabled` defaults **false** while the app is RUNNING, so a
  blanket apply would destroy it; pass `-var=quarantine_watch_enabled=true` (and
  any `qst_*`/`webcam` vars if re-enabling those).
- **History (why Option A exists):** pre-Option-A, a targeted apply reverted
  out-of-band env on that resource — a 2026-06-12 teardown apply silently
  flipped the live validator back to the stale `kilo` default for ~2 min. Env
  is now ignored, but the "defaults = production truth" rule stands.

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

**Live in Azure (usgovtexas compute, usgovvirginia data):** 13 drone-audio
Container Apps deployed on **real images** and Healthy (see the footprint table):
the hot path (ingest, voice-filter, detector, resampler, archiver, validator,
tak-publisher), the **Specter** 16k branch (detector-16k, validator-specter),
admin (min=1, no cold starts), gov-receiver, quarantine-watch, tak-receiver
(+ the co-tenant `qst`). `simulator` + `shaw_bridge` were **disabled/removed
2026-07-02** (Argos/QST remote permanently down). The
full chain is verified end to end: phones → Redis → detector
candidates → validator **CONFIRMED** → **Cosmos (201)** → admin. The management
plane is the **device-signed HTTPS endpoints** on `ingest` (Barrel Proof) + the
Cosmos `device_keys`/`device_slots` registry — **IoT Hub + DPS are DECOMMISSIONED**
(both hubs deleted 2026-06-20; `azurerm_iothub.main` removed from TF state,
`iothub.tf` tombstoned). Live senders: signed phones (GRANITE, MESO fleets) +
the gov Honolulu feed (`HNL01`, token-auth); archived Shaw audio remains
readable (the live Shaw pull is gone with the bridge).

Still open:
- **SPECTER — parallel 16 kHz branch DEPLOYED (2026-07-02, `specter.tf`).**
  `detector-16k` (5th `audio_bursts` group, `DETECTOR_MIN_SAMPLE_RATE=16000` so
  8 kHz gov/Shaw bursts skip it) → `detection_candidates_16k` →
  `validator-specter` (same cascade config + Shaw bank as prod;
  `VALIDATOR_GANON_V4_NAME=Specter`) → `detections_specter` (kept off
  `detections`; TAK never double-fires). Purpose: score the full 16 k band
  (phone anti-alias capture) beside the prod 8 k-equivalent path and compare
  Phantom vs Specter on the same bursts in admin Detections. TF default
  `enable_specter=true` so applies don't tear it down.
- **Fleet/admin sweep (2026-07-01/02):** signed-fleet 401 root-caused + fixed
  (`_check_auth` `signed=` exemption — no phone had ever streamed before this);
  **Camp Lejeune (MESO)** site added end-to-end and MESO phones streaming;
  device-id claims scan forward past any id ever seen (slots + `audio_catalog`
  + Redis) so retired numbers never reuse; admin **min=1** (cold starts gone);
  `/pipeline` page fixed (Running = registered consumers, new Idle column, real
  stream caps); Phantom/Specter labels on Detections; prebuilt phone kits
  (`phone/kit`, `phone/kit_rel` R8) with `provision.sh --wipe` reload path;
  **SoH history** (ToDo #2) + **gov listener live** (ToDo #1) — see Open ToDos.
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
  IoT OTA). Enforce is **per-origin** (`INGEST_ENFORCE_SIGNED_PREFIXES=<codeword prefixes>` →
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
  403 wrong-device). **Today phones don't use tokens at all** — the signature is
  their auth (`signed=` exemption); `INGEST_AUTH_TOKENS` now only gates token
  feeders (gov/webcam/any future bridge). Rolled with ZERO feeder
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
  log-only, or `tak_receiver_enabled=false` to remove the receiver.
  (FreeTAKServer + its web UI were deleted 2026-06-13 — external + open +
  never used by a real client. The tak_publisher hardening that came out of that
  era survives in its image: a 30 s CoT ping **heartbeat** detects a dead TCP
  peer whose first post-restart write silently "succeeds" into the kernel
  buffer, PEL redelivery re-reads unacked entries + XCLAIMs dead consumers'
  orphans, and dedup marks an id seen only AFTER a successful send. FTS setup
  notes are in git history if a real TAK server ever returns.)
- **`webcam_bridge`** (public-webcam live audio → ingest, `origin=webcam`,
  yt-dlp+ffmpeg → 16 kHz FLAC) is **staged OFF as of 2026-06-12** (app destroyed
  via `webcam_bridge_enabled=false`; `webcam-bridge:v2` stays in
  ACR — re-enable with `-var=webcam_bridge_enabled=true -var=webcam_bridge_image=…`).
  Was verified end-to-end (Cornell Panama fruit-feeder feed). yt-dlp gotchas are
  in `tools/webcam_bridge/README.md`. Not in the CI matrix.
- **Voice gate throughput — RESOLVED (Silero VAD).** The old AST transformer
  (~2.5 vCPU-s/burst) fell ~33 min behind on one replica and the ring trimmed
  bursts before processing (silent loss). **Silero VAD** (ONNX, no torch) runs
  **~17 ms/burst, ~59 burst/s/replica (~290 sensors)** — the audio-loss risk and
  new-sensor lag are gone. Still-correct AST-era fixes: per-replica unique
  consumer names (`AST_CONSUMER`=hostname) so the group distributes on scale-out.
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
- **Pipeline Status page** at `/pipeline` on the admin — **Redis-derived only**
  (the admin has no Container Apps ARM role): live per-group **lag**
  (the real keeping-up signal; XLEN/cap is shown but never alarmed for grouped
  streams — they pin at cap by design), a servers table where **Running = the
  stage's registered consumer count** (≈ live containers) + an **Idle** column
  (time since the freshest replica read; green <30 s), min/max as a static
  reference, the operator's
  last-3 reports, and a cost estimate. Stream caps in `pipeline.py` STREAMS
  mirror the producers' live MAXLEN — **keep in sync by hand on a maxlen
  change**. **Gov feed panel (2026-07-08):** status pill (RECEIVING / QUIET /
  FAILURES / POLLER STALE) + packet/burst counters + per-station last-audio ages,
  from the receiver's `gov:stats` hash + gov-origin `sensors:audio` heartbeats;
  the OWA ring (`audio_bursts_owa`, effective cap 10000 from the live producing
  workers) and `detector-owa` are in the backlogs/servers tables. Reports POST
  to `/api/pipeline/report` with `ADMIN_REPORT_TOKEN`
  (set live, NOT in admin.tf); Redis-backed store.
- **Archiver PEL leak — FIXED.** It read `>` only and Redis 6.0 has no XAUTOCLAIM,
  so entries delivered to dead consumers orphaned in the group PEL (~423k).
  `reclaim_orphans` XPENDING/XCLAIMs retained bodies; a trimmed reference is now
  ACKed only after a readable Blob outbox object proves the same `(stream,msg_id)`
  durable. Outbox mode sweeps at 60 s; unresolved tombstones remain pending with
  a CRITICAL alert rather than erasing the evidence.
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
- **Cosmos → Texas co-location — DONE (2026-06-11).** Serverless Cosmos is
  single-region, so the move was a new account **`drone-audio-detections-mchmr-tx`**
  (usgovtexas) + data copy (per-doc `ttl` recomputed against original `_ts` so
  absolute expiry was preserved) + app `*_COSMOS_ENDPOINT` repoints + delete of
  the Virginia account; TF reconciled via state surgery. **Lessons that stand:**
  (1) a data-store migration must inventory **CONSUMERS**, not just this repo's
  apps — the co-tenant `qst` app still pointed at the deleted account and its
  three QST-only containers were lost (recovered where a source existed;
  `qst_audit` history gone); (2) the **Python Cosmos SDK can't run
  cross-partition `GROUP BY`** — aggregate client-side (`SELECT VALUE` + count);
  (3) copied docs get a fresh `_ts`, so `_ts`-windowed views show migrated docs
  as new until the window ages out. The qst overlay fixes (`qst:v7/v8`) still
  need upstreaming to the qst source tree (not on this machine).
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
were **NOT ported** and are gone with the app — the full design notes and code
are recoverable from git history if ever needed. Two of its lessons live on in
the admin: detection windows key on Cosmos write time **`_ts`** (NOT
`captured_ms` — replayed audio's historical capture time hides everything; NOT
`confirmed_ms` — only ~60% of docs carry it) and **exclude the voice-gate audit**
(`kind=voice` / `model_name=ast`) so only drone detections show.

## Deployed footprint (sizing / cost basis)

Container Apps (Consumption, usgovtexas). Always-on cost = `min` replicas
running 24/7; `max` is the scale ceiling under load. **Hot-path consumers now
scale on CPU utilization 65%, not KEDA redis-streams** (the PEL trigger never
fired on lag — see the 500-sensor findings); tak-publisher still has the
redis-streams rule. Table = LIVE config **2026-08-11**, read via `az containerapp list` (1k-test
values are in `docs/STRESS_TEST_1K.md`). **20 apps.**

| App | vCPU | Mem | min | max | notes |
|---|---|---|---|---|---|
| admin | 2 | 4Gi | 1 | 1 | min=1 since 2026-07-02 (cold starts killed); 2/4Gi + max=1 for the Replay tab |
| archiver | 2.0 | 4Gi | 1 | 1 | quad + `audio_segments` + `audio_bursts_hold`; HOURLY windows, outbox prefix `outbox-quad/` |
| archiver-owa | 2.0 | 4Gi | 2 | 2 | `audio_bursts_owa`; **15-min** windows, outbox prefix `outbox/`. **Now min=max=2** (was single-replica by design) |
| blob-finalizer | 1.5 | 3Gi | 0 | 1 | `FINALIZER_MODE=disabled` — deployed but not finalizing. KEDA on both finalizer queues |
| detector | 1 | 2Gi | 2 | 6 | Angels Envy **Triple Oak** (YAMNet+head, −50 dBFS RMS floor) |
| detector-16k | 1 | 2Gi | 1 | 3 | **Specter** stage 1 (skips <16 kHz bursts) |
| detector-owa | 2.0 | 4Gi | 3 | 3 | **Navi** (replaced Thrifty 2026-08-07); reads `navi_windows`, fixed 3 replicas |
| finalizer-feed | 1 | 2Gi | 1 | 1 | Blob change-feed dispatcher → `blob-finalizer-live-jobs` |
| gov-receiver | 0.5 | 1Gi | 1 | 1 | gov blob → Redis ingress; `RECV_MODE=dispatch` → `gov-inbound-events` queue |
| gov-worker | 1.0 | 2Gi | 6 | 12 | queue workers; **min raised to 6** (was 1) for the OCONUS/backfill load |
| ingest | 0.5 | 1Gi | 1 | 5 | HTTPS + management plane (enroll / SoH / device-config) |
| navi-assembler | 1.0 | 2Gi | 1 | 1 | OWA bursts → 150 s windows on `navi_windows` |
| quarantine-watch | 0.25 | 0.5Gi | 1 | 1 | anomaly watchdog, **ALERT-ONLY** |
| tak-publisher | 0.25 | 0.5Gi | 1 | 2 | sink=tak → tak-receiver:8087 |
| tak-receiver | 0.25 | 0.5Gi | 1 | 1 | tak-publisher's CoT SINK — **not** an idle tool; never delete while tak-publisher runs |
| tracker | 0.25 | 0.5Gi | 1 | 1 | Bloodhound multi-sensor track fusion |
| validator | 0.5 | 1Gi | 2 | 10 | GANON v6p **Phantom** (in-process, 8 kHz, candidates-only); **max raised to 10** |
| validator-specter | 0.5 | 1Gi | 1 | 3 | **Specter** stage 2 → `detections_specter` |
| voice-filter | 0.5 | 1Gi | 2 | 6 | Silero VAD sidecar; ALSO stamps `sensors:audio` for the quad ring |
| qst | 1 | 2Gi | 1 | 6 | co-tenant operator web app (not in this repo's TF) |
| webcam-bridge / simulator / shaw-bridge / resampler / detector-8k | — | — | — | — | ⏹ off or removed (webcam 2026-06-12; simulator + shaw-bridge 2026-07-02; resampler + detector-8k with the Kilo/8k path 2026-07-12 — images stay in ACR, count-gated re-enable) |

Always-on baseline (sum of `min` replicas, drone-audio): **~10.0 vCPU + ~20 GiB**
(Specter pair +1.5 vCPU, gov-receiver +0.5, admin min=1 +2.0 vs the ~6.5 vCPU
2026-06 steady state; shaw-bridge −0.5 removed). The hot-path consumers run
min=2 to hold data→detect <1 s — the
micro-queue at min=1 produced a >1 s tail even on real phone traffic; KEDA never
tripped because low-but-bursty load doesn't build PEL backlog. The
co-tenant `qst` app adds ~1.0 vCPU in the same RG (not counted here). After the
Silero gate + the AE/GANON cascade, **no service is heavy anymore** — all
hot-path models are measured cheap (Silero 0.017, AE 0.054, GANON v6p ~0.04–0.09
vCPU-s/burst), though the 500-run showed real compute lands ~15-25% above the
per-burst estimates. Compute is no longer the cost driver; see
`docs/COST_MODEL.md` (+ `scripts/cost_projection.py`, the single source of truth
for totals + the chart). admin `/pipeline` shows
the live estimate. **NOTE: if the 10-sensor sim is re-enabled, add +2.0 vCPU / ~$60/mo Gov.**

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
(`prod` kept forever, `Hot→Cool→Archive`). Chart: `artifacts/Cost_Projection_Azure.svg`
(+ `.png`) — one panel per fleet, three lines (Compute / Archive / Total).
**Second (UNTESTED) scenario** — pre-allocated reserved-VM compute at ≥300
sensors (~$47/vCPU/mo Gov, saves ~9–17%): `artifacts/Cost_Projection_Azure_PreAllocated.{svg,png}`
+ the "pre-allocated" section in `docs/COST_MODEL.md`. Both charts + tables come
from `scripts/cost_projection.py`.

Recalculated bottom-up **2026-07-03** (`scripts/cost_projection.py`, the source
of truth for this table + the chart) against the **live 10.0 vCPU / 20 GiB
baseline** (Specter pair + gov-receiver + admin min=1; FTS/shaw/review gone;
Redis C1; Log Analytics ~0.3 GB/day ≈ $30/mo at 10 devices). Gov ~list, +25%
uplift. Vs the June 8.0-vCPU model this is a flat **~+$65/mo Gov** at every
fleet size — no slope change.

| Sensors | Compute/mo (flat) | Archive/mo @12 / @36 | **Total/mo: yr-1 → 3-yr** | Annual yr-1 / yr-3 run-rate |
|--:|--:|--:|--:|--:|
| 10   | $344   | $20 / $45       | **$559 → $584**     | $6.7k / $7.0k |
| 100  | $527   | $185 / $435     | **$1,028 → $1,278** | $12.3k / $15.3k |
| 300  | $933   | $550 / $1,310   | **$2,068 → $2,828** | $24.8k / $33.9k |
| 500  | $1,339 | $915 / $2,180   | **$3,107 → $4,372** | $37.3k / $52.5k |
| 1000 | $2,354 | $1,830 / $4,355 | **$5,709 → $8,234** | $68.5k / $98.8k |

Compute = baseline idle (10.0 vCPU ≈ $324/mo Gov) + measured per-sensor (≈0.02 vCPU/sensor); flat in time. (Annual = 12 × that year's monthly run-rate.)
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
