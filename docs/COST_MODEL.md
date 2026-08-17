# Cost model — drone-audio-sensor (Azure Government)

Derived from the live deployed footprint (see LLM_CONTEXT.md → "Deployed footprint").
Figures are **USD, commercial Consumption rates** with a flagged **Gov uplift**;
confirm against the Azure **Government** price sheet before quoting.

> **2026-07-03 — baseline is now 10.0 vCPU / 20 GiB** (FTS pair + shaw-bridge
> gone; Specter pair + gov-receiver + admin min=1 added — see the compute table).
> All projection tables and both charts were **re-run at this baseline**
> (`scripts/cost_projection.py`); the shift vs the June 8.0-vCPU model is a flat
> **~+$65/mo Gov** at every fleet size — no slope change.
>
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

## Compute — always-on `min` replicas (24/7, live 2026-07-03)

vCPU/GiB columns are the always-on contribution (per-replica × `min`); idle/active
$ are commercial (×1.25 for Gov).

| App | vCPU×min | GiB×min | idle $/mo | active $/mo |
|---|---|---|---|---|
| voice-filter (Silero VAD, min=2) | 1.0 | 2 | 26 | 78 |
| detector (Angels Envy Triple Oak, min=2) | 2.0 | 4 | 52 | 156 |
| detector-16k (Specter stage 1, min=1) | 1.0 | 2 | 26 | 78 |
| validator (GANON v6p Phantom, min=2) | 1.0 | 2 | 26 | 78 |
| validator-specter (Specter stage 2, min=1) | 0.5 | 1 | 13 | 39 |
| ingest | 0.5 | 1 | 13 | 39 |
| resampler | 0.5 | 1 | 13 | 39 |
| archiver | 0.5 | 1 | 13 | 39 |
| gov-receiver | 0.5 | 1 | 13 | 39 |
| tak-publisher | 0.25 | 0.5 | 6 | 20 |
| quarantine-watch | 0.25 | 0.5 | 6 | 20 |
| admin (min=1 since 2026-07-02 — cold starts killed) | 2.0 | 4 | 52 | 156 |
| tak-receiver (min=0) / webcam / simulator / shaw-bridge (off) | — | — | 0 | 0 |
| **always-on total** | **10.0 vCPU** | **20 GiB** | **~$259** | **~$781** |

> Gov (×1.25): **~$324 idle / ~$976 active** per month. Commercial **~$259 / ~$781**.

> **Live-validated 2026-07-03** (`az containerapp list`, MCHMR/Gov): always-on
> baseline **10.0 vCPU / 20 GiB**. Changes vs the 2026-06-13 8.0-vCPU model: the
> FreeTAKServer pair (−1.75) and shaw-bridge (−0.5) are gone; the Specter pair
> (+1.5), gov-receiver (+0.5), and admin min 0→1 (+2.0) were added. **No IoT
> Hub**; Redis **C1**; Cosmos serverless (usgovtexas, + `soh_history` ~7 RU/SoH
> write); Storage LRS Hot; ACR Basic; **Log Analytics PerGB2018, 30-day
> retention**. NOTE: billing-API
> read is RBAC-denied on the RG-scoped account, so dollar figures are bottom-up
> from this rate card, not Cost-Management actuals.

## Blob-source archive redesign — excluded from these baseline totals

The Blob Finalizer design for durable ZIP/drop input is not included in the
baseline or projection tables below. Deployment state varies by environment;
do not quote savings until that environment's shadow/canary measurements are
collected. The redesign changes transaction shape, not the canonical archive
or its long-term FLAC capacity:

- an all-historical ZIP performs zero Redis `XADD`s and creates no per-burst
  stream-archiver outbox objects;
- a mixed ZIP sends only intervals still inside the 30-minute live window
  through bounded Redis admission;
- retained intervals still produce the same hourly FLAC revision, stable
  manifest, SOH, and one stable Cosmos `audio_catalog` row per device/hour;
- the source ledger adds Cosmos reads/writes for leases, state transitions,
  hour/event dispositions, and recovery proof; and
- the full-fidelity ZIP is retained in restricted recovery storage and tiered
  to Azure Archive only after verified completion. Raw deletion is not a cost
lever in the current design.

The release candidate deliberately buys memory safety at the archive boundary:
the primary archiver moves from 0.5 vCPU/1 GiB to 2 vCPU/4 GiB, matching OWA,
and an enabled finalizer runs one 2-vCPU/4-GiB replica. Before measured usage,
the incremental primary envelope is roughly $39/mo idle or $117/mo active at
the commercial rates above (~$49/$146 with the provisional Gov multiplier).
The enabled finalizer envelope is roughly $52/mo idle or $156/mo active
(~$65/$195 Gov). These are ceilings for budgeting, not measured bills; queue
processing and Container Apps idle billing determine the realized mix. The
256-MiB decoded-partition bound and 4-GiB containers are data-safety controls,
not cost-tuning knobs.

Cosmos `audio_catalog` is the authoritative discovery index and must remain
current. Its fenced upsert is part of active completion, not an optional
best-effort transaction that may be disabled to save RU. If it fails, the queue
job remains pending and source storage is retained for retry. Shadow mode never
writes the production catalog, so shadow RU measurements include only its
isolated operational ledger, not a fake production availability record.

Model the incremental Blob path from measured quantities rather than assumed
provider prices:

```text
monthly finalizer compute
  = active vCPU-s * Gov vCPU rate + active GiB-s * Gov memory rate

monthly raw recovery capacity
  = retained compressed source GiB-month * Archive storage rate
    + pending Hot/Cool source GiB-month * corresponding tier rate

monthly finalizer operations
  = landing read/list + canonical revision/manifest/lease operations
    + recovery copy/verify/tier + queue operations + Event Grid delivery

monthly Cosmos delta
  = source-ledger RU + normalized SOH-history RU
    + required audio_catalog RU (same logical row count as today)

avoided operations
  = historical Redis XADD/consumer work
    + historical per-burst outbox PUT/LIST/GET/DELETE work
```

Canonical FLAC capacity must not be counted as a saving; the exact same archive
remains. Raw recovery capacity is additional and cumulative for the approved
retention period. Duplicate landing plus recovery capacity also overlaps while
work is pending and before any approved landing deletion.

The Terraform candidate sizes one running finalizer replica at 2 vCPU / 4 GiB
in shadow/active mode and scales up on queue depth. Before cutover, measure and
record at least:

- ZIP bytes, expanded PCM bytes, channels, duration, and peak RSS;
- recent versus historical interval counts and actual Redis XADDs;
- Blob operations by type, bytes by Hot/Cool/Archive tier, and recovery overlap
  time;
- queue/Event Grid operations and worker active vCPU/GiB seconds;
- ledger, SOH, and catalog request/RU totals including retry injection; and
- detector/validator/voice lag at the configured maximum admission rate.

Publish monthly and yearly low/expected/high projections from those measured
values before requesting active cutover. Correctness gates override cost:
pending, failed, quarantined, and recovery objects have no age-only delete rule,
and a current catalog row cannot be traded away for lower RU.

The earlier right-sizing
(detector 2/4→1/2, validator 1/2→0.5/1) still holds per-replica. KEDA adds active
replicas above the baseline only under burst load.

## Magnetometer (`mag/` + `mag_anomalies`) — negligible

Added 2026-08-13 (frames) / 2026-08-17 (anomaly events). Bounded and small:

| item | volume | cost |
|---|---|---|
| mag frames → blob | ~7.6 KB × ~23/min fleet-wide ≈ **250 MB/mo** | ~$0.005/mo (Hot), tiers to Cool at 30 d |
| anomaly events → Cosmos `mag_anomalies` | ~6 events per 300 frames measured ⇒ **< 1 k docs/mo**, ~400 B each | **< $0.01/mo** RU + storage |
| detection CPU | ~25–40 ms per frame, one 61.7 s frame per device per 61.7 s ⇒ **< 2 % of one vCPU** fleet-wide | absorbed by existing ingest replicas — no scale change |

No new app, no new ring, no KEDA scaler. The only structural cost is `libsndfile1`
+ numpy/soundfile in the ingest image (~30 MB), which affects pull time, not run
cost. **Scaling note:** all three line items are per-device-linear, so at 10× the
mag fleet this is still under a dollar a month.

## Fixed backing services

Redis C1 $75 · Cosmos serverless ~$15 · Storage ~$5 ·
ACR Basic $5 · Log Analytics ~$50 = **~$150/mo** (was ~$175; −$25 IoT Hub eliminated)

## Totals (current load, ~few sensors)

Compute (idle floor → active ceiling) + backing ~$150 commercial (~$188 Gov):

| | Monthly | Annual |
|---|---|---|
| Commercial (idle floor → active ceiling) | **$409 – $931** | **$4.9k – $11.2k** |
| **Gov (+~25% uplift, est)** | **$511 – $1,164** | **$6.1k – $14.0k** |

Working number (lightly loaded, min replicas mostly idle): **~$409/mo commercial,
~$511/mo Gov (~$6.1k/yr)**. The active *ceiling* (~$1,164/mo Gov) only applies
under sustained load that keeps every min replica hot 24/7.

## Scaling — current / 100 / 300 / 500 / 1000 sensors

Model: **fixed baseline** (~$17/day Gov: always-on min replicas mostly idle
[$324/mo] + backing [~$188/mo]) **+ per-sensor variable**. Per sensor: compute
~0.025 vCPU ≈ $0.08/day
Gov + non-compute (SoH-to-Cosmos, Cosmos, Storage, Log Analytics) ~$1.6/sensor/mo ≈
$0.05/day ⇒ **~$0.13/sensor/day Gov**. (No IoT-msg term — SoH now lands via signed
`/v1/soh` on ingest, not IoT Hub.)

Single source of truth: **`scripts/cost_projection.py`** (also generates
`artifacts/Cost_Projection_Azure.{svg,png}`). Total/mo = Compute(flat) + Platform(grows
with fleet) + Archive(grows with time); figures below are the **year-1 run-rate**
(archive at ~12 mo), Gov, re-run **2026-07-03** at the 10.0 vCPU baseline.

| Sensors | bursts/s | **Daily (Gov)** | **Monthly (Gov)** | **Annual (Gov)** |
|---:|---:|---:|---:|---:|
| 10 (≳ today's fleet) | ~2 | ~$19 | ~$559 | ~$6.7k |
| 100 | 20 | ~$34 | ~$1.03k | ~$12.3k |
| 300 | 60 | ~$69 | ~$2.07k | ~$24.8k |
| 500 | 100 | ~$104 | ~$3.1k | ~$37.3k |
| 1000 | 200 | ~$190 | ~$5.7k | ~$68.5k |

Commercial ≈ Gov ÷ 1.25. Annual = 12 × monthly run-rate; **actual year-1 is
~5–10% lower** at large fleets (archive ramps from $0), and the **3-year run-rate
is higher** as prod archive accumulates — see the Fleet×time chart. Band ≈
**±40%**, now driven by **Log Analytics verbosity + Storage retention + SoH/Cosmos
volume**, NOT compute (which is measured) and no longer IoT Hub units
(decommissioned). The 2026-07-03 baseline correction (10.0 vs 8.0 vCPU) adds
~$65/mo Gov flat — visible at the small end (~$495 → ~$559), negligible at 1000
(~$5.6k → ~$5.7k).

> **vs prior models:** original (AST gate + assumed-heavy detector) put 1000
> sensors at ~$1.66M/yr Gov; post-Silero estimate ~$849k; **measured AE/GANON +
> right-sizing ⇒ ~$68.5k/yr** run-rate (~$62k actual year-1) — ~14× below the
> original. The earlier "detector is the dominant uncertainty" is resolved: it's
> cheap, and the residual uncertainty is Log Analytics + archive retention.

## UNTESTED scenario — pre-allocated (reserved-VM) compute at ≥300 sensors

Assumption **(NOT yet validated — modeling only)**: above ~300 sensors, stop
Container Apps horizontal autoscale and run the compute footprint on a
**pre-allocated reserved VM pool**, billed FLAT 24/7. This trades pay-per-use for
a lower per-vCPU rate — worth it once the hot-path replicas run sustained-hot
(the consumption *active* rate ~$94/vCPU/mo Gov is ~2× a 1-yr reserved VM). Rate
anchored to the 2026-06 500-run crossover (~$8.3k/yr reserved at ~14.75 vCPU ⇒
**~$47/vCPU/mo Gov**, 1-yr reserved incl. mem/overhead); provision vCPU = 10
baseline + 0.02/sensor. **Platform + archive unchanged.** Chart:
`artifacts/Cost_Projection_Azure_PreAllocated.{svg,png}`; model in `scripts/cost_projection.py`.

| Sensors | prov. vCPU | Compute/mo (reserved) | **Total/mo (yr-1)** | vs consumption |
|--:|--:|--:|--:|--:|
| 300  | 16 | $752   | **$1,886** | −$181/mo (−9%) |
| 500  | 20 | $940   | **$2,708** | −$399/mo (−13%) |
| 1000 | 30 | $1,410 | **$4,765** | −$944/mo (−17%) |

Day/month/year (Gov, blended — consumption <300, reserved ≥300):

| Sensors | Day | Month | Year | mode |
|--:|--:|--:|--:|--|
| 10   | ~$19  | ~$559   | ~$6.7k  | consumption |
| 100  | ~$34  | ~$1,028 | ~$12.3k | consumption |
| 500  | ~$90  | ~$2,708 | ~$32.5k | **pre-allocated** |
| 1000 | ~$159 | ~$4,765 | ~$57.2k | **pre-allocated** |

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
2. **Storage retention** — archive GB scales with fleet × retention. Existing
   simulator/canonical policies may be tuned under their approved contracts,
   but Blob Finalizer pending, failed, quarantined, and durable recovery sources
   cannot be age-deleted. Raw recovery retention/deletion requires a separate
   explicit privacy/cost decision; the current implementation retains it. Only
   proof-gated source-delete safety copies in the separate `raw-delete-hold`
   container have a bounded lifecycle: base blobs, prior versions, and snapshots
   are deleted only after their respective lifecycle age exceeds a configured
   threshold of at least seven days. The rule's container-prefix filter excludes
   `raw-recovery` and `quarantine`.
3. **SoH volume → Cosmos + Log Analytics** — SoH @ 60 s ≈ 1,440 reports/day/sensor
   now lands via signed `/v1/soh` on ingest (no IoT Hub units to bump). Lengthen the
   SoH interval to trim Cosmos writes + log lines at large fleets.
4. **Fixed baseline** — ~15 always-on min replicas (10.0 vCPU). The deliberate
   adds: admin min=1 (operator latency) and the Specter pair (model comparison) —
   drop Specter (`enable_specter=false`) or share processes if idle cost matters
   at small fleets.
5. ~~Cheap voice gate~~ ✅ Silero. ~~Measure/optimize the detector~~ ✅ AE/Kilo
   measured + right-sized. **Edge/GPU inference is no longer needed for cost** —
   only pursue it for offline/disconnected operation or extreme (10k+) fleets.

## To finalize for Gov
Replace the commercial rates above with the **Azure Government** unit prices per
SKU and re-run the arithmetic.
