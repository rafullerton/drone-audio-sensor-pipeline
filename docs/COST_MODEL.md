# Cost model — drone-audio-sensor (Azure Government)

Derived from the live deployed footprint (see CLAUDE.md → "Deployed footprint").
Figures are **USD, commercial Consumption rates** with a flagged **Gov uplift**;
confirm against the Azure **Government** price sheet before quoting.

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

> **Container Apps billing nuance:** a `min`-replica that's *warm but not
> processing* bills at the **idle** rate (~⅓ of active). Our background
> consumers process Redis bursts much of the time, so real cost sits between the
> idle floor and the active ceiling below — closer to active for the two
> real-model services (ast-filter, detector) which do heavy CPU per burst.

## Compute — always-on `min` replicas (24/7)

| App | vCPU×min | GiB×min | idle $/mo | active $/mo |
|---|---|---|---|---|
| ast-filter (real AST) | 2 | 4 | 52 | 156 |
| detector (real TF/YAMNet) | 2 | 4 | 52 | 156 |
| validator (real Ganon) | 1 | 2 | 26 | 78 |
| ingest | 0.5 | 1 | 13 | 39 |
| resampler | 0.5 | 1 | 13 | 39 |
| archiver | 0.5 | 1 | 13 | 39 |
| shaw-bridge | 0.5 | 1 | 13 | 39 |
| tak-publisher | 0.25 | 0.5 | 6 | 19 |
| review | 0 (scale-to-zero) | — | 0 | 0 |
| admin | 0 (scale-to-zero) | — | 0 | 0 |
| **always-on total** | **7.25 vCPU** | **14.5 GiB** | **~$186** | **~$558** |

KEDA scales ast-filter/detector/validator/resampler/ingest **out** under burst
load (up to their `max`), adding active usage beyond this baseline.

## Fixed backing services

Redis C1 $75 · IoT Hub S1 $25 · Cosmos serverless ~$15 · Storage ~$5 ·
ACR Basic $5 · Log Analytics ~$50 = **~$175/mo**

## Totals

| | Monthly | Annual |
|---|---|---|
| Commercial (idle floor → active ceiling) | **$361 – $733** | **$4.3k – $8.8k** |
| **Gov (+~25% uplift, est)** | **$451 – $917** | **$5.4k – $11k** |

Midpoint working number: **~$550/mo commercial, ~$700/mo Gov (~$8k/yr)** before
load-driven scale-out.

## Cost levers (biggest first)

1. **The two real-model services dominate** — ast-filter + detector at 2 vCPU/4Gi
   each are ~⅔ of compute. If latency tolerates it, drop them to 1 vCPU/2Gi and
   let KEDA absorb bursts (roughly halves their line).
2. **Log Analytics** is the fuzziest line — 10 chatty apps can ingest several
   GB/day. Trim log verbosity (the Cosmos SDK + per-burst INFO logs) to control it.
3. **Redis C1** is fixed; only needed for the hot stream. Right-sized already.
4. **review/admin scale-to-zero** already removes ~1 vCPU of always-on (done).
5. **simulator** is staged OFF (count=0) — no cost.

## To finalize for Gov
Replace the commercial rates above with the **Azure Government** unit prices per
SKU (Container Apps active/idle vCPU-s + GiB-s, Redis C1, IoT Hub S1, Cosmos
serverless RU, Storage, Log Analytics GB) and re-run the same arithmetic.
