# Cost model — drone-audio-sensor (Azure Government)

Derived from the live deployed footprint (see CLAUDE.md → "Deployed footprint").
Figures are **USD, commercial Consumption rates** with a flagged **Gov uplift**;
confirm against the Azure **Government** price sheet before quoting.

> **2026-06 update — voice gate moved AST → Silero VAD.** The AST transformer was
> the dominant per-burst cost (~2.5 vCPU-s/burst, measured). It's been replaced by
> **Silero VAD** (ONNX, ~0.017 vCPU-s/burst — ~150x cheaper), so the voice gate is
> no longer a per-sensor scaling driver. The **detector** (Kilo Lani CNN) is now
> the lone heavy per-burst model and the dominant cost at scale.

## Rate card (commercial, sourced)

| Item | Rate | Source |
|---|---|---|
| Container Apps — active vCPU | $0.000024 / vCPU-s | Container Apps pricing |
| Container Apps — active memory | $0.000003 / GiB-s | Container Apps pricing |
| Container Apps — **idle** vCPU (warm min-replica) | $0.000008 / vCPU-s | Container Apps billing |
| Container Apps — **idle** memory | $0.000001 / GiB-s | Container Apps billing |
| Free grant / sub / mo | 180k vCPU-s + 360k GiB-s + 2M req | Container Apps pricing |
| Azure Cache for Redis — Standard **C1** (1 GB) | ~$55–101 / mo (used $75) | Redis pricing |
| IoT Hub — **S1** × 1 unit | $25 / mo | IoT Hub pricing |
| Cosmos DB — serverless | $0.25 / M RU + $0.25 / GB-mo (~$15 est) | usage-based |
| Storage — Standard_LRS Hot | ~$0.018 / GB-mo + ops (~$5 est) | usage-based |
| ACR — Basic | ~$5 / mo | ACR pricing |
| Log Analytics | ~$2.76 / GB ingested (~$50 est) | log-volume dependent |

Working rule of thumb: **1 always-on vCPU (+ its ~2 GiB) ≈ $2.6/day commercial,
~$3.25/day Gov** at the active rate (~⅓ that at the idle rate).

> **Container Apps billing nuance:** a `min`-replica that's *warm but not
> processing* bills at the **idle** rate (~⅓ of active). Background consumers
> process Redis bursts much of the time, so real cost sits between the idle floor
> and the active ceiling — closer to active for the **detector** (heavy CPU per
> burst). The Silero voice gate is so light it's near the idle floor.

## Compute — always-on `min` replicas (24/7)

| App | vCPU×min | GiB×min | idle $/mo | active $/mo |
|---|---|---|---|---|
| ast-filter (**Silero VAD**) | 0.5 | 1 | 13 | 39 |
| detector (real Kilo Lani CNN) | 2 | 4 | 52 | 156 |
| validator (real Ganon) | 1 | 2 | 26 | 78 |
| ingest | 0.5 | 1 | 13 | 39 |
| resampler | 0.5 | 1 | 13 | 39 |
| archiver | 0.5 | 1 | 13 | 39 |
| shaw-bridge | 0.5 | 1 | 13 | 39 |
| webcam-bridge | 0.5 | 1 | 13 | 39 |
| review (min=1, live WS) | 0.5 | 1 | 13 | 39 |
| tak-publisher | 0.25 | 0.5 | 6 | 19 |
| admin | 0 (scale-to-zero) | — | 0 | 0 |
| **always-on total** | **6.75 vCPU** | **13.5 GiB** | **~$175** | **~$526** |

The **detector** is now ~⅓ of always-on compute by itself; the voice gate dropped
from $52–156/mo (AST, 2/4Gi) to $13–39/mo (Silero, 0.5/1Gi). KEDA scales the
stream consumers out under burst load (up to `max`), adding active usage above
this baseline.

## Fixed backing services

Redis C1 $75 · IoT Hub S1 $25 · Cosmos serverless ~$15 · Storage ~$5 ·
ACR Basic $5 · Log Analytics ~$50 = **~$175/mo**

## Totals (current load, ~9 sensors)

| | Monthly | Annual |
|---|---|---|
| Commercial (idle floor → active ceiling) | **$350 – $700** | **$4.2k – $8.4k** |
| **Gov (+~25% uplift, est)** | **$440 – $875** | **$5.3k – $10.5k** |

Midpoint working number: **~$520/mo commercial, ~$650/mo Gov (~$7.8k/yr)** before
load-driven scale-out. (~Flat vs the AST baseline at this size — the AST→Silero
saving offsets the added webcam-bridge + review-min1.)

## Scaling — current / 100 / 300 / 500 / 1000 sensors

Each sensor = **0.2 bursts/sec** (one 5 s burst / 5 s). Per-burst hot-path compute
(vCPU·s/burst → vCPU per sensor at 0.2 burst/s):

| Stage | vCPU/sensor | basis |
|---|---:|---|
| voice gate (**Silero VAD**) | ~0.002 | **measured** ~17 ms/burst (~290 sensors / 0.5-vCPU replica) — effectively flat |
| **detector** (Kilo Lani CNN) | ~0.4 | **estimate** (unmeasured) — now the dominant per-burst line |
| ingest + resampler + archiver | ~0.2 | light per-burst work |
| validator (Ganon) | ~0.1 | candidates only (gate fires), not every burst |
| **total** | **~0.7** | band **0.5–1.1**, detector-driven |

At ~$3.25/vCPU-day Gov ⇒ **~$2.3 / sensor / day** compute (mid). Plus per-sensor
non-compute (IoT msgs, Cosmos, Storage, logs) ~$2/sensor/mo and fixed ~$220/mo Gov.

| Sensors | bursts/s | **Daily (Gov)** | **Monthly (Gov)** | **Annual (Gov)** |
|---:|---:|---:|---:|---:|
| current (~9) | ~1.8 | ~$15 | ~$450 | ~$5.4k |
| 100 | 20 | ~$240 | ~$7.3k | ~$87k |
| 300 | 60 | ~$710 | ~$21k | ~$257k |
| 500 | 100 | ~$1,180 | ~$35k | ~$426k |
| 1000 | 200 | ~$2,360 | ~$71k | ~$849k |

Commercial ≈ Gov ÷ 1.25. Compute is ~85–90% of every row at ≥100 sensors.

> **vs the pre-Silero model:** the AST gate added ~0.7 vCPU/sensor on its own, so
> these figures are **~45–50% lower** than the prior table (1000 sensors was
> ~$1.66M/yr Gov; now ~$849k/yr mid).

**Dominant uncertainty is now the DETECTOR (unmeasured):**

| detector cost | vCPU/sensor (total) | 1000-sensor Gov/yr |
|---|---:|---:|
| low | 0.5 | ~$590k |
| mid | 0.7 | ~$850k |
| high | 1.1 | ~$1.3M |

➡ **Benchmark the Kilo Lani detector's per-burst latency next** (same method used
for Silero) — it now moves the 1000-sensor number by ±$350k/yr. The voice gate is
no longer worth measuring further.

**Architecture note:** 1000 sensors = ~200 inferences/sec through the detector →
~100+ replicas (today's `max`=6). At that scale, change the architecture (below),
not the replica count.

## Cost levers (biggest first)

1. **Edge detector inference** — run the detector on-device with the existing
   `drone_classifier_binary.tflite`; cloud only validates flagged candidates.
   Now the single largest cloud line, and the path to **truly sublinear** cloud
   cost (gate is already flat; offloading the detector makes per-sensor compute
   near-flat).
2. **GPU inference** (Container Apps GPU / AKS) for the detector — far cheaper per
   inference than CPU at volume.
3. ~~**Cheap voice gate before the heavy models**~~ ✅ **DONE** — Silero VAD
   replaced the AST transformer (~150x cheaper/burst).
4. **Log Analytics** — 10+ chatty apps can ingest several GB/day; trim per-burst
   INFO + Cosmos SDK logs.
5. ~~**Batch inferences**~~ ✅ implemented (detector scores the whole Redis read in
   one forward); re-benchmark per-burst cost at scale.
6. **review/admin scale-to-zero** (admin done; review pinned min=1 for the live
   WebSocket — set `review_min_replicas=0` for REST-only use).

## To finalize for Gov
Replace the commercial rates above with the **Azure Government** unit prices per
SKU (Container Apps active/idle vCPU-s + GiB-s, Redis C1, IoT Hub S1, Cosmos
serverless RU, Storage, Log Analytics GB) and re-run the same arithmetic.
