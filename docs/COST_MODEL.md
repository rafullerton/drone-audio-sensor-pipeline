# Cost model — drone-audio-sensor (Azure Government)

Derived from the live deployed footprint (see LLM_CONTEXT.md → "Deployed footprint").
Figures are **USD, commercial Consumption rates** with a flagged **Gov uplift**;
confirm against the Azure **Government** price sheet before quoting.

> **2026-06 — all hot-path models now MEASURED + cascade reworked.** The voice
> gate moved AST → **Silero VAD** (~0.017 vCPU-s/burst). The detector moved to
> **Angels Envy** first pass (YAMNet head, **0.054 vCPU-s/burst measured**;
> the live build is **Angels Envy Triple Oak** with a −50 dBFS loudness floor
> that skips silent bursts, slightly *lowering* per-burst cost). The validator is
> now **GANON v6p "Phantom"** (~0.04–0.09 vCPU-s/burst warm, candidates only).
> The old model assumed the detector cost ~0.4 vCPU/sensor — reality is ~**8×
> cheaper**. Net: **compute is no longer the scaling driver**; fixed baseline +
> per-sensor backing services (Log Analytics, Storage) dominate.
>
> **2026-06-20 — IoT Hub decommissioned.** Both IoT hubs (S1 + F1 sim) were
> deleted; the device-signing management plane now rides the existing ingest
> Container App + Cosmos at no separate cost. All IoT Hub line items below are
> **removed** (the S1 ~$25/mo and DPS are gone, not re-homed).
>
> **2026-06-13 — baseline RECALCULATED against the live footprint: 4.75 → 8.0
> vCPU / 9.5 → 16 GiB** (drone-audio, simulator off). The +3.25 vCPU is the
> **FreeTAKServer pair** (+1.75, incl. the nginx proxy sidecar), the **hot-path
> consumers moving to min=2** (+2.0: ast/detector/validator, for the latency
> tail), minus webcam-bridge off (−0.5). Effect: **~+$105/mo Gov FLAT at every
> fleet size** — biggest *relative* impact at small fleets, negligible at 1000.
> Backing-service SKUs, the per-sensor compute slope, and the archive term are
> unchanged (reconfirmed live). A co-tenant `qst` app adds ~0.5 vCPU / ~$16/mo
> Gov in the same RG (not folded into the drone-audio totals below).

## Rate card (commercial, sourced)

| Item | Rate | Source |
|---|---|---|
| Container Apps — active vCPU | $0.000024 / vCPU-s | Container Apps pricing |
| Container Apps — active memory | $0.000003 / GiB-s | Container Apps pricing |
| Container Apps — **idle** vCPU (warm min-replica) | $0.000008 / vCPU-s | Container Apps billing |
| Container Apps — **idle** memory | $0.000001 / GiB-s | Container Apps billing |
| Azure Cache for Redis — Standard **C1** (1 GB) | ~$55–101 / mo (used $75) | Redis pricing |
| ~~IoT Hub — **S1** × 1 unit~~ | ~~$25 / mo~~ — **eliminated 2026-06-20** (decommissioned) | — |
| Cosmos DB — serverless | $0.25 / M RU + $0.25 / GB-mo (~$15 est) | usage-based |
| Storage — Standard_LRS Hot | ~$0.018 / GB-mo + ops (~$5 est) | usage-based |
| ACR — Basic | ~$5 / mo | ACR pricing |
| Log Analytics | ~$2.76 / GB ingested (~$50 est) | log-volume dependent |

Rule of thumb: **1 always-on vCPU (+ ~2 GiB) ≈ $2.6/day commercial, ~$3.25/day
Gov** at the active rate (~⅓ that idle).

## Measured per-burst compute (2 threads ≈ a 2-vCPU replica)

| Stage | ms/burst | vCPU-s/burst | runs on |
|---|---:|---:|---|
| **Silero VAD** (voice gate) | 17 | 0.017 | every burst |
| **Angels Envy** (detector, YAMNet+head) | 27 | 0.054 | every burst |
| **Kilo Lani** (validator) | 38 | 0.08 | candidates only (~10–20% of bursts) |
| ingest + resampler + archiver | — | ~0.02 (est) | every burst |

⇒ every-burst hot path ≈ **0.025 vCPU per sensor** (1 sensor = 0.2 burst/s).
Both ML models are ~30–40× cheaper than the previous model's guess.

## Compute — always-on `min` replicas (24/7, live 2026-06-13)

vCPU/GiB columns are the always-on contribution (per-replica × `min`); idle/active
$ are commercial (×1.25 for Gov).

| App | vCPU×min | GiB×min | idle $/mo | active $/mo |
|---|---|---|---|---|
| voice-filter (Silero VAD, min=2) | 1.0 | 2 | 26 | 78 |
| detector (Angels Envy Triple Oak, min=2) | 2.0 | 4 | 52 | 156 |
| validator (GANON v6p, min=2) | 1.0 | 2 | 26 | 78 |
| ingest | 0.5 | 1 | 13 | 39 |
| resampler | 0.5 | 1 | 13 | 39 |
| archiver | 0.5 | 1 | 13 | 39 |
| shaw-bridge | 0.5 | 1 | 13 | 39 |
| fts (FreeTAKServer core) | 1.0 | 2 | 26 | 78 |
| fts-ui (proxy sidecar + Flask) | 0.75 | 1.5 | 19 | 58 |
| tak-publisher | 0.25 | 0.5 | 6 | 20 |
| review / admin (scale-to-zero, min=0) | — | — | 0 | 0 |
| webcam-bridge / simulator (off) | — | — | 0 | 0 |
| **always-on total** | **8.0 vCPU** | **16 GiB** | **~$207** | **~$624** |

> Gov (×1.25): **~$259 idle / ~$780 active** per month. Commercial **~$207 / ~$624**.

> **Live-validated 2026-06-13** (`az`, MCHMR/Gov): deployed footprint —
> always-on baseline **8.0 vCPU / 16 GiB** (`review`+`admin` min=0, `webcam`+
> `simulator` off); the hot-path consumers (ast/detector/validator) run **min=2**
> for the data→detect <1s tail. **No IoT Hub** (S1 + F1 sim hub deleted
> 2026-06-20; mgmt plane rides ingest + Cosmos); Redis
> **C1**; Cosmos serverless (usgovtexas); Storage LRS Hot; ACR Basic; **Log
> Analytics PerGB2018, 30-day retention** (~0.2–0.35 GB/day ≈ ~$30/mo Gov at low
> load — but now feeds more apps incl. FTS/qst, so watch it). NOTE: billing-API
> read is RBAC-denied on the RG-scoped account, so dollar figures are bottom-up
> from this rate card, not Cost-Management actuals.

The 4.75 → 8.0 vCPU growth since 2026-06-07 is the FreeTAKServer pair (+1.75),
the hot-path min=2 bump (+2.0), minus webcam off (−0.5). The earlier right-sizing
(detector 2/4→1/2, validator 1/2→0.5/1) still holds per-replica. KEDA adds active
replicas above the baseline only under burst load.

## Fixed backing services

Redis C1 $75 · Cosmos serverless ~$15 · Storage ~$5 ·
ACR Basic $5 · Log Analytics ~$50 = **~$150/mo** (was ~$175; −$25 IoT Hub eliminated)

## Totals (current load, ~10 sensors)

Compute (idle floor → active ceiling) + backing ~$150 commercial (~$188 Gov;
down from ~$175/~$219 — the −$25 IoT Hub is gone, shaving ~$25/mo commercial /
~$31/mo Gov off every figure below; the table is not yet re-run):

| | Monthly | Annual |
|---|---|---|
| Commercial (idle floor → active ceiling) | **$382 – $799** | **$4.6k – $9.6k** |
| **Gov (+~25% uplift, est)** | **$478 – $999** | **$5.7k – $12.0k** |

Working number (lightly loaded, min replicas mostly idle): **~$382/mo commercial,
~$478/mo Gov (~$5.7k/yr)**. The active *ceiling* (~$999/mo Gov) only applies under
sustained load that keeps every min replica hot 24/7. (Prior 2026-06-07 model said
~$560/mo Gov working / ~$735 ceiling — understated because it used the 4.75 vCPU
baseline; the realistic floor is now ~$478 and the ceiling ~$999.)

## Scaling — current / 100 / 300 / 500 / 1000 sensors

Model: **fixed baseline** (~$15/day Gov: always-on min replicas mostly idle +
backing) **+ per-sensor variable**. Per sensor: compute ~0.025 vCPU ≈ $0.08/day
Gov + non-compute (SoH-to-Cosmos, Cosmos, Storage, Log Analytics) ~$1.6/sensor/mo ≈
$0.05/day ⇒ **~$0.13/sensor/day Gov**. (No IoT-msg term — SoH now lands via signed
`/v1/soh` on ingest, not IoT Hub.)

Single source of truth: **`scripts/cost_projection.py`** (also generates
`Cost_Projection_Azure.{svg,png}`). Total/mo = Compute(flat) + Platform(grows
with fleet) + Archive(grows with time); figures below are the **year-1 run-rate**
(archive at ~12 mo), Gov.

| Sensors | bursts/s | **Daily (Gov)** | **Monthly (Gov)** | **Annual (Gov)** |
|---:|---:|---:|---:|---:|
| current (~10) | ~2 | ~$16 | ~$495 | ~$5.9k |
| 100 | 20 | ~$32 | ~$0.96k | ~$11.6k |
| 300 | 60 | ~$67 | ~$2.0k | ~$24k |
| 500 | 100 | ~$101 | ~$3.0k | ~$36.5k |
| 1000 | 200 | ~$188 | ~$5.6k | ~$67.7k |

Commercial ≈ Gov ÷ 1.25. Annual = 12 × monthly run-rate; **actual year-1 is
~5–10% lower** at large fleets (archive ramps from $0), and the **3-year run-rate
is higher** as prod archive accumulates — see the Fleet×time chart. Band ≈
**±40%**, now driven by **Log Analytics verbosity + Storage retention + SoH/Cosmos
volume**, NOT compute (which is measured) and no longer IoT Hub units (decommissioned). The 2026-06-13 baseline correction
(+8.0 vs 4.75 vCPU) adds ~$105/mo Gov flat — visible at the small end (current
~$450 → ~$495), negligible at 1000 (~$5.0k → ~$5.6k incl. fuller platform/archive).

> **vs prior models:** original (AST gate + assumed-heavy detector) put 1000
> sensors at ~$1.66M/yr Gov; post-Silero estimate ~$849k; **measured AE/GANON +
> right-sizing ⇒ ~$68k/yr** run-rate (~$61k actual year-1) — ~14× below the
> original. The earlier "detector is the dominant uncertainty" is resolved: it's
> cheap, and the residual uncertainty is Log Analytics + archive retention.

## UNTESTED scenario — pre-allocated (reserved-VM) compute at ≥300 sensors

Assumption **(NOT yet validated — modeling only)**: above ~300 sensors, stop
Container Apps horizontal autoscale and run the compute footprint on a
**pre-allocated reserved VM pool**, billed FLAT 24/7. This trades pay-per-use for
a lower per-vCPU rate — worth it once the hot-path replicas run sustained-hot
(the consumption *active* rate ~$94/vCPU/mo Gov is ~2× a 1-yr reserved VM). Rate
anchored to the 2026-06 500-run crossover (~$8.3k/yr reserved at ~14.75 vCPU ⇒
**~$47/vCPU/mo Gov**, 1-yr reserved incl. mem/overhead); provision vCPU = 8
baseline + 0.02/sensor. **Platform + archive unchanged.** Chart:
`Cost_Projection_Azure_PreAllocated.{svg,png}`; model in `scripts/cost_projection.py`.

| Sensors | prov. vCPU | Compute/mo (reserved) | **Total/mo (yr-1)** | vs consumption |
|--:|--:|--:|--:|--:|
| 300  | 14 | $658   | **$1,792** | −$211/mo (−11%) |
| 500  | 18 | $846   | **$2,614** | −$428/mo (−14%) |
| 1000 | 28 | $1,316 | **$4,671** | −$973/mo (−17%) |

Day/month/year (Gov, blended — consumption <300, reserved ≥300):

| Sensors | Day | Month | Year | mode |
|--:|--:|--:|--:|--|
| 10   | ~$16  | ~$495   | ~$5.9k  | consumption |
| 100  | ~$32  | ~$963   | ~$11.6k | consumption |
| 500  | ~$87  | ~$2,614 | ~$31.4k | **pre-allocated** |
| 1000 | ~$156 | ~$4,671 | ~$56.0k | **pre-allocated** |

Caveats (why UNTESTED): the headline excludes **HA/peak headroom (~+20% vCPU)**,
the **orchestration layer** (AKS/VMSS control plane + ops), and reserved-capacity
commitment risk. **3-yr reservations (~$29/vCPU/mo Gov) cut the compute term ~40%
further**; pay-as-you-go dedicated VMs (~$77/vCPU/mo) would erase the saving.
Below 300 sensors consumption stays cheaper (idle replicas bill at ⅓ the active
rate). The 300-sensor switch point is the *assumption*, not a measured crossover.

## Cost levers (biggest first, post-measurement)

Compute is no longer the driver, so the levers shifted:
1. **Log Analytics ingestion** — 10+ apps at per-burst INFO can be several GB/day;
   the fuzziest and now likely-largest variable line. Trim log verbosity.
2. **Storage retention** — archive GB scales with fleet × retention; tier/expire
   aggressively (sim→delete 48h already; tune prod Archive window).
3. **SoH volume → Cosmos + Log Analytics** — SoH @ 60 s ≈ 1,440 reports/day/sensor
   now lands via signed `/v1/soh` on ingest (no IoT Hub units to bump). Lengthen the
   SoH interval to trim Cosmos writes + log lines at large fleets.
4. **Fixed baseline** — 9 always-on min replicas. Drop more to scale-to-zero
   (admin already) or share processes if idle cost matters at small fleets.
5. ~~Cheap voice gate~~ ✅ Silero. ~~Measure/optimize the detector~~ ✅ AE/Kilo
   measured + right-sized. **Edge/GPU inference is no longer needed for cost** —
   only pursue it for offline/disconnected operation or extreme (10k+) fleets.

## To finalize for Gov
Replace the commercial rates above with the **Azure Government** unit prices per
SKU and re-run the arithmetic.
