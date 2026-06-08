# Cost model — drone-audio-sensor (Azure Government)

Derived from the live deployed footprint (see CLAUDE.md → "Deployed footprint").
Figures are **USD, commercial Consumption rates** with a flagged **Gov uplift**;
confirm against the Azure **Government** price sheet before quoting.

> **2026-06 — all hot-path models now MEASURED + cascade reworked.** The voice
> gate moved AST → **Silero VAD** (~0.017 vCPU-s/burst). The detector moved to
> **Angels Envy** first pass (YAMNet head, **0.054 vCPU-s/burst measured**) with
> **Kilo Lani** as the validator (~0.08 vCPU-s/burst, candidates only). The old
> model assumed the detector cost ~0.4 vCPU/sensor — reality is ~**8× cheaper**.
> Net: **compute is no longer the scaling driver**; fixed baseline + per-sensor
> backing services (Log Analytics, Storage, IoT Hub) dominate.

## Rate card (commercial, sourced)

| Item | Rate | Source |
|---|---|---|
| Container Apps — active vCPU | $0.000024 / vCPU-s | Container Apps pricing |
| Container Apps — active memory | $0.000003 / GiB-s | Container Apps pricing |
| Container Apps — **idle** vCPU (warm min-replica) | $0.000008 / vCPU-s | Container Apps billing |
| Container Apps — **idle** memory | $0.000001 / GiB-s | Container Apps billing |
| Azure Cache for Redis — Standard **C1** (1 GB) | ~$55–101 / mo (used $75) | Redis pricing |
| IoT Hub — **S1** × 1 unit | $25 / mo (~400k msgs/day) | IoT Hub pricing |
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

## Compute — always-on `min` replicas (24/7, right-sized 2026-06)

| App | vCPU×min | GiB×min | idle $/mo | active $/mo |
|---|---|---|---|---|
| ast-filter (Silero VAD) | 0.5 | 1 | 13 | 39 |
| detector (Angels Envy) | 1.0 | 2 | 26 | 79 |
| validator (Kilo Lani) | 0.5 | 1 | 13 | 39 |
| ingest | 0.5 | 1 | 13 | 39 |
| resampler | 0.5 | 1 | 13 | 39 |
| archiver | 0.5 | 1 | 13 | 39 |
| shaw-bridge | 0.5 | 1 | 13 | 39 |
| webcam-bridge | 0.5 | 1 | 13 | 39 |
| review (scale-to-zero, min=0) | — | — | 0 | 0 |
| tak-publisher | 0.25 | 0.5 | 7 | 20 |
| admin | 0 (scale-to-zero) | — | 0 | 0 |
| **always-on total** | **4.75 vCPU** | **9.5 GiB** | **~$125** | **~$375** |

> **Live-validated 2026-06-07** (`az`, MCHMR/Gov): deployed footprint matches —
> always-on baseline **4.75 vCPU / 9.5 GiB** (`review`+`admin` min=0, `simulator`
> off); **IoT Hub S1×1** (+ free F1 sim hub), **10 registered devices**; Redis
> **C1**; Storage LRS Hot, **archive ~0 GB so far**; **Log Analytics ~0.2–0.35
> GB/day (~$30/mo Gov)** — modest, not a runaway at current load. KEDA observed
> scaling `validator` to 3 replicas on candidate backlog even at ~10 devices.

Right-sizing (detector 2/4→1/2 after AE measured ~1.1 GiB; validator 1/2→0.5/1
after Kilo measured ~0.44 GiB) cut the always-on baseline ~⅓ from the Kilo/Ganon
era. KEDA adds active replicas above this only under burst load.

## Fixed backing services

Redis C1 $75 · IoT Hub S1 $25 · Cosmos serverless ~$15 · Storage ~$5 ·
ACR Basic $5 · Log Analytics ~$50 = **~$175/mo**

## Totals (current load, ~9 sensors)

| | Monthly | Annual |
|---|---|---|
| Commercial (idle floor → active ceiling) | **$310 – $585** | **$3.7k – $7.0k** |
| **Gov (+~25% uplift, est)** | **$390 – $735** | **$4.7k – $8.8k** |

Working number: **~$450/mo commercial, ~$560/mo Gov (~$6.7k/yr)**.

## Scaling — current / 100 / 300 / 500 / 1000 sensors

Model: **fixed baseline** (~$15/day Gov: always-on min replicas mostly idle +
backing) **+ per-sensor variable**. Per sensor: compute ~0.025 vCPU ≈ $0.08/day
Gov + non-compute (IoT msgs, Cosmos, Storage, Log Analytics) ~$1.6/sensor/mo ≈
$0.05/day ⇒ **~$0.13/sensor/day Gov**.

| Sensors | bursts/s | **Daily (Gov)** | **Monthly (Gov)** | **Annual (Gov)** |
|---:|---:|---:|---:|---:|
| current (~9) | ~1.8 | ~$15 | ~$450 | ~$5.4k |
| 100 | 20 | ~$30 | ~$0.9k | ~$11k |
| 300 | 60 | ~$60 | ~$1.8k | ~$22k |
| 500 | 100 | ~$90 | ~$2.7k | ~$33k |
| 1000 | 200 | ~$165 | ~$5.0k | ~$60k |

Commercial ≈ Gov ÷ 1.25. Band ≈ **±40%**, now driven by **Log Analytics
verbosity + Storage retention + IoT Hub units**, NOT compute (which is measured).

> **vs prior models:** original (AST gate + assumed-heavy detector) put 1000
> sensors at ~$1.66M/yr Gov; post-Silero estimate ~$849k; **measured AE/Kilo +
> right-sizing ⇒ ~$60k/yr** — ~14× below the original. The earlier "detector is
> the dominant uncertainty" is resolved: it's cheap.

## Cost levers (biggest first, post-measurement)

Compute is no longer the driver, so the levers shifted:
1. **Log Analytics ingestion** — 10+ apps at per-burst INFO can be several GB/day;
   the fuzziest and now likely-largest variable line. Trim log verbosity.
2. **Storage retention** — archive GB scales with fleet × retention; tier/expire
   aggressively (sim→delete 48h already; tune prod Archive window).
3. **IoT Hub units** — SoH @ 60 s ≈ 1,440 msgs/day/sensor; an S1 unit covers
   ~280 sensors. Lengthen the SoH interval to defer unit bumps.
4. **Fixed baseline** — 9 always-on min replicas. Drop more to scale-to-zero
   (admin already) or share processes if idle cost matters at small fleets.
5. ~~Cheap voice gate~~ ✅ Silero. ~~Measure/optimize the detector~~ ✅ AE/Kilo
   measured + right-sized. **Edge/GPU inference is no longer needed for cost** —
   only pursue it for offline/disconnected operation or extreme (10k+) fleets.

## To finalize for Gov
Replace the commercial rates above with the **Azure Government** unit prices per
SKU and re-run the arithmetic.
