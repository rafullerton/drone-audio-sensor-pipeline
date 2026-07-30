# Drone Audio Sensor System — Architectural History & Timeline

**Key takeaway:** The system was built twice in ~10 weeks. It began as a **GCP-native proof-of-concept** (inception **2026‑05‑21**), then was **completely re-architected and rebuilt native to Azure Government** starting **2026‑06‑05** (the "Bourbon Trail" pipeline). From there it hardened rapidly: IoT Hub was ripped out for a custom device-signing plane (**Barrel Proof**, cutover 06‑20), a second **OWA/OCONUS** pipeline was stood up (early July), and the phone app absorbed on-device detection to become the **unified Bonded 4.x edge app** (late July), retiring the separate Stillhouse edge app. **End-to-end detection latency is sub-second** — averaging ~0.65 s (p95 ~0.74 s) from data entering the pipeline to a confirmed detection delivered to the warfighter (TAK).

> **Provenance.** Two git repos exist on disk. The **GCP origin** — `~/dev/drone-audio-sensor` (106 commits, 2026‑05‑21 → 06‑05) — is read-only and is the authoritative source for anything before the rebuild. The **Azure rebuild** — `~/dev/drone-audio-sensor-pipeline` (~726 commits, 258 merged PRs, from 2026‑06‑05) — is the canonical repo today. **The two share 2026‑06‑05 as last-GCP / first-Azure commit day** — that is the migration boundary. No single commit says "migrated on X"; the Azure repo begins at the rebuild and only *references* the GCP system (Cloud Run / Firestore / Memorystore / 1‑second frames).

---

## 📖 Glossary (codename → function)

- **Angels Envy (AE)** — primary fast detector (YAMNet head + dense drone classifier), cascade stage 1. **"Triple Oak"** = AE with a −50 dBFS RMS loudness floor.
- **GANON** — template-matcher validator, cascade stage 2. **Phantom** = GANON on 8 kHz; **Specter** = GANON on 16 kHz.
- **Thrifty** — lightweight ONNX detector for OWA/OCONUS audio.
- **Kilo Lani** — spectrogram-CNN detector (retired).
- **Cask** — on-device (edge) detector label, distinct from cloud Phantom/Specter.
- **Bloodhound** — multi-sensor track-fusion engine (map track layer).
- **Barrel Proof** — device-signing management plane (phone JWS + Azure verify) that replaced Azure IoT Hub; **Rickhouse** = the enrollment service.
- **Bonded** — primary phone app (raw audio + SoH); **Bonded 4.x** = unified edge app. **Stillhouse** — former on-device edge app, folded into Bonded. **Gauger** — passive device-health monitor (Knox bench phones).
- **Moonraker / Multivox** — gov data source labels (blob / multi-channel station).
- **OWA** — One-Way Attack: UAS/drones for one-way strike missions (the OCONUS threat class).

---

## 🅰️ Era 0 — GCP origin (2026‑05‑21 → 06‑05)

Fundamentally different architecture from today: phones held a **persistent bidirectional gRPC stream** to a **Cloud Run** gateway, sending **16 kHz mono PCM in 1‑second frames**; **Firestore** = device registry + keys + detections (TTL); **Memorystore Redis** = hot state + `audio_frames`; **Pub/Sub** = detections → TAK; **Cloud Build** deploy; MDM via **AMAPI**. Phone versioning was **Gen 2.x**. GCP projects: `drone-audio-sensor` (main), `argosuat` (publisher), `argos-487318` (hosts Cloud Run `aftac-argos-ganon`).

| Date (2026) | Component | Change |
| :--- | :--- | :--- |
| **May 21** | **inception** | GCP repo initial commit; **Sessions 1–5 land day one**: proto + Android streaming core; gRPC gateway + Terraform; YAMNet inference worker + detection pipeline; TAK publisher + Android hardening; device auth + kiosk + monitoring + operator docs. |
| May 22 | admin/phone | Admin dashboard + device lifecycle state machine; network-setup flow + connectivity watchdog; Leaflet/OSM Status map; Cloud Build deploy. |
| May 23–24 | simulator | 10 pinned perimeter sensors; SOH page. |
| May 27 | inference | Trained **YAMNet + dense drone classifier** embedded; simulator streams **5‑second** audio/cycle; drone-subtype characterization. |
| May 28–30 | inference | YAMNet heads expanded to 6 subtypes, then **retrained on 17.9k embeddings** (DroneAudioset + confounders); "Unknown drone" vs "Unknown source"; GCP recreate runbook + Firestore re-import. |
| May 31 | docs | Program docs (Exec Summary, CONOPS, Project Plan, Tech Reference); Constant-Overwatch / Jackalope / CONUS architecture diagrams. |
| Jun 1 | audio/inference | **Lossless FLAC** via `AudioFrame.codec`; FLAC→WAV for **NiFi**; replay-fleet harness; sim stations moved to **Patrick SFB**; **seconds-of-evidence (cadence-aware) gate**; `argos-bridge` pull for 33 SH‑* stations. |
| Jun 2 | argos/sites | argos-bridge per-clip GPS + BigQuery fallback; per-site grouping. |
| Jun 3 | phone/fleet | mock-TAK receiver; `argosuat`/us-west2 defaults; **Gen 2.3** phone; SoH expansion; seed **500‑phone** test; **argos-live-pull** on Argos Pub/Sub; **named the YAMNet head "Angels Envy"**; prep **1,000‑phone** test; detection TTL 1 h→24 h. |
| Jun 4 | inference | Cross-project gRPC egress-cost test; **AE hard-negative retune 0.5→0.70**; AudioSet confounder veto (frog/insect/train). |
| **Jun 5** | **migration point** | **Last GCP commit** — same day the Azure repo's first commits land. GCP→Azure cutover. |

*Supporting GCP-era artifacts:* Argos historical audio in GCS `gs://aftac-argos-dataflow-unzipped/ensco/SH/…` (backfill range 2026‑04‑01 → 06‑06, ~2 TB); the `argos-ganon` mirror is a 2026‑04‑08 snapshot of the AFTAC Cloud Run detector. `phone/README.md` records: *"Audio is 5‑second bursts now (was 1‑second frames on GCP)."*

---

## 🅱️ Era 1 — Azure rebuild ("Bourbon Trail"), 2026‑06‑05 → today

Azure **US Government**, sub MCHMR, RG **BattleLabAFTAC**; data plane `usgovvirginia`, compute `usgovtexas`.

### June — rebuild, promotion, and the IoT cutover

| Date (2026) | Component | Change |
| :--- | :--- | :--- |
| **Jun 5** | **all** | Full stack ported in one day: **ingest** (HTTPS burst→Redis stream), **detector** (Angels Envy stage 1), **validator** (GANON v4 stage 2), **resampler** (16k→8k split), **archiver** (hourly FLAC + tiered lifecycle), **tak_publisher** (CoT, drop sink), **admin** (dashboard, Cosmos detections "Firestore parity" TTL), **simulator**, **phone** Azure port (IoT Hub mgmt + twin OTA + HTTPS ingest), CI (ACR). Audio pipeline shifts **1‑sec frames → 5‑sec bursts**. |
| Jun 6 | infra/detector | Region pins (Texas compute after Virginia AKS capacity failures); cascade experiments (Kilo Lani ↔ AE); real AE + cloud resampler; **AST → Silero VAD** voice gate. |
| Jun 7–8 | cascade/validator | Cascade = **AE first pass + Kilo validator**; **GANON v4 warm in-process** (dual latency); voice policy **tag-not-strip + strip-at-archive**; phone UNPROCESSED mic. |
| Jun 9–10 | admin/sim/infra | Username/password auth + site-scoped RBAC (Entra + local); **Replay tab**; scale sim fleet 10→50→500; de-vendor models → model-agnostic repo; CPU autoscaling (Redis scaler never fired). |
| **Jun 11** | infra | **Repo cutover — this becomes the canonical GitHub repo** (old `drone-audio-sensor-azure` archived); **Cosmos migrated Virginia → `…-mchmr-tx` (usgovtexas)**; archiver PEL-leak / ghost-backlog fix; Pipeline Status page. |
| **Jun 12** | validator/TAK | **GANON v6p promoted → "Phantom"** (`validator:v6p-fused-v1`); TF default validator kilo → ganon‑v4; **FreeTAKServer + web UI** stood up. |
| **Jun 13** | detector/TAK/auth | **AE "Triple Oak" −50 dBFS floor LIVE**; **FreeTAKServer removed → `tak_receiver`** (CoT + admin TAK tab); **ingest per-device auth enforced**; **admin auth live** (Entra + Argon2id); `review/` app retired into admin. |
| Jun 14–17 | voice/shaw/archiver | **Voice gate rewired to a parallel sidecar off the hot path**; Shaw clean‑WAV fix; archiver hourly-blob dup fix; heartbeat `last_ms=captured_ms`. |
| **Jun 18** | voice/validator | **Voice sidecar ROLLED to production** (Silero, ack-after-durable-verdict); GANON **HGB 2-stage cascade** added. |
| **Jun 19** | validator/phone/security | **HGB cascade promoted to prod**; **10 s GANON window** (stitch prev burst → Shaw recall); sensor-security suite (revoke/rotate, **per-device OTA SAS**, quarantine-watch); phone red-team hardening (encrypted secrets, cert pinning); device-identity obfuscation (codeword IDs; drop site/origin from the phone). |
| **Jun 20** | **IoT cutover** | **Azure IoT Hub + DPS fully DECOMMISSIONED** (both hubs deleted). Management plane is now device-signed HTTPS — **"Barrel Proof"**: `/v1/enrollment/*` (**Rickhouse**), signed `/v1/soh`, Azure-signed `/v1/device-config`, signed OTA + remote commands. Phone runs IoT-free. (5-phase cutover, PRs #9–#14.) Knox batch enrollment + Pending Phones page. |
| **Jun 21 → ~Jul 2** | detector (incident) | **Debug-image incident:** prod detector silently ran `detector:debug-blantons2-v1` (processed only BLANTONS‑002), degrading fleet detection until rolled back (~Jul 2), with a lingering revision found ~Jul 8. |
| Jun 23–30 | phone | Codeword sites (Camp Lejeune); server-authoritative site at enrollment; prebuilt phone kit (APK + provision.sh, R8-obfuscated); **Gen 3.30** in-app 48k→16k anti-alias decimation, remove start/stop buttons. |

### July — OWA, the gov feed, scaling, edge, and gen4

| Date (2026) | Component | Change |
| :--- | :--- | :--- |
| **Jul 1** | validator | **Specter — parallel 16 kHz branch deployed**; Detections labeled **Phantom (8k) / Specter (16k)**. |
| **Jul 2** | infra/incident | **Option A drift policy** (`ignore_changes=[image,env]`); **Simulator + Shaw-bridge disabled in cloud** (Argos/QST down); debug-image found & rolled back; **SoH history** Cosmos container live. |
| **Jul 3** | gov/OWA | **Thrifty ONNX OWA detector integrated**; **gov poller LIVE** (RedVox/ENSCO SAS/blob listener); OWA YouTube dataset (635 piston segs). |
| **Jul 4** | OWA/gov | **Two independent detection pipelines deployed** — per-site **Quad vs OWA routing**; **gov geographic routing** (US→quad, OCONUS/water→OWA). |
| **Jul 6** | detector | **Kilo Lani deployed as 3rd quad detector** (8k single-pass → `detections_kilo`). |
| **Jul 8** | gov (incident) | **First 19 real gov packets destroyed** (`owa-geo-v2` shipped without `geo_site.py` + a finally-delete); fixed in v3/v4 (quarantine `failed/`, `gov:stats`). |
| Jul 9–10 | stillhouse/admin/tracker | **Stillhouse edge-detection app** (on-device GANON via Chaquopy; **pure-numpy RF gate, bit-exact** — Chaquopy has no sklearn); admin **"Cask" label** for edge; **live Map page**; **Bloodhound** track-fusion engine (offline → live map layer). |
| **Jul 11** | redis/detector/stillhouse | **Redis scaled Standard C1 (1 GB) → Premium P1 (6 GB)** (candidate-stream eviction); **Kilo path parked**; detector-owa OOM 2→4 GiB; **Stillhouse SH 1.2–1.5** OTA, event-audio proven end-to-end. |
| **Jul 12** | repo/gov/validator | **Repo cleanup (7 batches, codename sanitization)**; gov_receiver **queue architecture** (dispatcher + KEDA workers); **Kilo deleted for good**; `sensor_meta` container. |
| **Jul 13** | fleet/gov | Deleted zombie **resampler** + (mistakenly) **tak-receiver** → broke TAK publish 6.6 h → **tak-receiver recreated same day** (it is tak-publisher's CoT sink); phone clock-sync from ingest HTTP Date. |
| **Jul 14** | gov/detector | **Gov 0/0 fix** (`STATION_LOC` pins 6 no-GPS MV stations, else **Null Island** archive-only); **detector env-prefix bug fixed → suppression window 60 → 30 s** (was silently ignored); **Gauger** device-health monitor app introduced (3rd Knox app). |
| **Jul 15** | phone/OWA | **ota_converge** scheduled fleet-roll job; **Thrifty MIN_SECONDS_OVER=10** FP brake (60→7/hr); **OWA → Cosmos mirror** activated; Bonded 3.42/3.43/3.44 (capture self-heal, external 3.5 mm mic, OTA guard). |
| **Jul 16** | archiver/gov/tracker | **Archiver multistream** (OWA + hold rings were memory-only ~2 wks); Null Island hold-ring; **Gen 3.46** hourly recorder-recycle + per-device latency metric. |
| Jul 17–18 | gauger/admin | Gauger GG 1.11–1.14; **live R&D Status page** (bench thermal); track heading marker. |
| **Jul 19** | gov-worker/ops | **gov-worker KEDA cutover** to azure-blob `inbound-backlog` scaler (min1/max8; poison→`quarantine` 30 d, `held/`→`held-drain` 14 d); admin Servers min/max **live via scale-reflector**; GANON code review + **v6p pool-config regression** found. |
| **Jul 20** | archiver/validator | **Archiver split into two apps** (`…-archiver-owa`); **GANON `stop_after_first` / s1_0.0_prod** config live (TP gate fully open); **ganon_v4_pkg vendored via git subtree**. |
| **Jul 21** | admin/ops | **admin auto-deploy-on-merge** watcher (ends multi-chat deploy churn); admin-UI ownership moves to the health chat; GANON per-detection payload persisted to Cosmos. |
| **Jul 22** | phone/detector | **Gen 3.48–3.50** — cloud kiosk toggle + system-owned Wi-Fi + full Gauger-parity SoH + 60 s screen timeout; **replay-inject** tool; **AE Patrick-DJI ROC** (needs head retrain); GANON DJI template negative result. |
| Jul 23–24 | validator/admin/stillhouse | GANON SF/DJI cascade configs; **SH 1.10 / SH 1.11 & Bonded 3.51** (accuracy-aware GPS + `locate` command); admin **SOH page** (window selector, decimated history, thermal bands); threat-model docs. |
| **Jul 25** | admin/sources | Retire R&D Status + Playback pages; classify gov data sources (Multivox MV####, Moonraker gov-blob) for routing/labeling. |
| **Jul 26** | gauger/gov | **Gauger GG 1.15–1.17** — SoH GPS location object (ts/accM) + admin **Force-GPS via co-located Gauger** (shows Gauger position as the gov sensor's GPS fix); gov **multi-channel (MV) → per-channel devices**. |
| Jul 27–28 | validator/admin | GANON `window_start_ms` match anchor; GANON detections export; **RBAC/ABAC Keycloak** redesign proposal + Authz Test page. |
| **Jul 29** | phone/edge | **Bonded 4.0 unified edge app** — folds Stillhouse edge GANON into Bonded (embedded CPython/Chaquopy), **retires Stillhouse**; 3 capture modes (**raw / edge / both**) off one AudioRecord, arm64-only 82.7 MB APK (PR #258). **Bonded 4.1** (PR #259): **`ganon_push.py`** — remotely push per-device GANON params/templates to edge phones (version-gated on-device reload) + live SoH config read-back. |

---

## 🧬 Component evolution (what each became)

- **Primary detector:** Angels Envy → briefly Kilo Lani → AE first-pass with Kilo as validator → **AE "Triple Oak"** (−50 dBFS floor). AE remains stage 1.
- **Validator (GANON):** v4 → warm in-process → v6p (**Phantom**, 8k) → **Specter** (parallel 16k branch); SF/DJI cascade configs + `s1_0.0_prod` open-TP-gate = live quad config.
- **Kilo Lani:** detector → validator → 3rd comparison detector → **deleted (07‑12)**.
- **Voice gate:** AST → **Silero VAD** → parallel **sidecar off the hot path** → **prod (06‑18)**.
- **resampler:** 16k→8k split (06‑05) → **deleted as an idler (07‑13)**.
- **TAK sink:** FreeTAKServer → **tak_receiver** (CoT sink for tak_publisher).
- **Management plane:** IoT Hub + DPS → **Barrel Proof device-signing + Rickhouse enrollment**; **IoT Hub decommissioned (06‑20)**.
- **Stillhouse edge app:** on-device GANON (07‑09) → SH 1.2–1.11 → **folded into Bonded 4.0, retired (07‑29)**.
- **Phone app:** Gen 2.x (GCP) → Gen 3.16→3.52 (Azure) → **Bonded 4.0/4.1 unified edge app (07‑29)**.
- **gov_receiver:** A/B harness → live blob→Redis (07‑03) → **dispatcher + KEDA workers** (07‑12) → quarantine container + azure-blob autoscale (07‑19) → multi-channel per-channel devices (07‑26).
- **archiver:** one hourly-FLAC app (06‑05) → **split into two apps** (OWA + quad, 07‑20).
- **Data stores:** Cosmos "Firestore parity" → **Virginia → usgovtexas** (06‑11); **Redis C1 → P1** (executed 07‑11).
- **Tracker:** **Bloodhound** multi-sensor fusion (07‑10).

---

## ⏳ Standing dated facts / expirations
- **`held-drain`** gov container drains ~**2026‑08‑02** (14‑day TTL from 07‑19).
- **Gov write-SAS** `gov-write2` on `govinboundmchmr/inbound` expires **2026‑09‑18**; retained direct-path write-SAS expires **2027‑01‑02**.
- **OTA APK SAS** is 7‑day per-device (re-minted by `twin_refresh.py`).

## ⚠️ Caveats
- The **GCP→Azure hand-off date (06‑05)** is inferred from both repos sharing that last/first commit day; no single doc states it. The GCP repo (`~/dev/drone-audio-sensor`) is the authority for anything pre‑06‑05.
- Several changes were applied **out-of-band via `az`** (Redis SKU, image/env, gov-worker replicas, archiver-owa creation) and are **invisible to git/terraform** — they exist only in the per-chat session logs and auto-memory.
- Auto-memory carries staleness banners; the *dates inside* are reliable history, but "currently live" claims may have since moved.

*Sources: full git history of both repos, 258 merged PRs, `docs/LLM_CONTEXT.md`, the gitignored `LOCAL_SESSION_*` / `PHONE_SESSION` / `REPLAY_RUNBOOK` files, `ganon_v4_pkg/Changes.md`, the device-signing plan doc, and 42 auto-memory files.*
