# 1,000-sensor stress test — plan + runbook

Goal: ramp the simulator fleet 500 → 1,000 (~200 bursts/s) at **+50 sensors per
hour**, watching for the point where any stage stops keeping up, and prove the
pipeline holds (or find and fix what breaks). Cost is explicitly not a
constraint — this is a test tool.

> **Snapshot warning (2026-07-03):** the "already done" values below were the
> June test-prep state and have since been reverted/changed — steady state today
> is detector 2/6, voice-filter 2/6, validator 2/4, resampler 1/3, and
> `audio_bursts` MAXLEN **10000** (plus the Specter pair as a 5th/6th consumer
> load on Redis, and the simulator app is **deleted** — re-enable via
> `simulator_enabled=true` before any ramp). Re-derive the prep table against
> live config before the next run; the procedure/walls/decision rules below
> still stand.

## Already done (2026-06-11, live + in TF)

| Change | Value | Why |
|---|---|---|
| `audio_bursts` MAXLEN (`INGEST_REDIS_MAXLEN` + `SIM_REDIS_MAXLEN`) | 2000 → **6000** | retention at 200 bursts/s: 10 s → ~30 s; a consumer stall no longer trims undelivered bursts immediately. NOTE: the voice gate is now a parallel consumer (not a relay), so `audio_bursts` is trimmed by its **producers** — both must agree, lowest maxlen wins. (`AST_SINK_MAXLEN` / `audio_bursts_raw` retired.) |
| detector max | 10 → **16** (min 6) | was pinned at max=10 during the 500 run |
| voice-filter (ast-filter) max | 10 → **14** (min 6) | 9 of 10 active at 500 |
| validator max | 8 → **12** (min 6) | 7 of 8 active at 500 |
| resampler max | 6 → **8** (min 3) | headroom |

Mins are deliberately unchanged: KEDA's CPU rule does scale these stages *under
sustained load*, and the raised maxes give it room. If lag grows while CPU sits
under the 65% trigger (the known I/O-bound failure mode), bump the min for that
stage manually — that's an "obvious fix, continue" case.

Memory check (live, 500 sensors): Redis C1 at 353 MB / 1.02 GB with the old
caps; the raised caps add ~+130 MB worst-case → ~50% used. Policy is
`allkeys-lru`, so **evictions are silent data loss — `evicted_keys` must stay
0** (the check script alarms on it).

## Simulator scaling (PLANNED — no changes yet)

One Python process at 2 vCPU drove ~100 bursts/s comfortably. 200/s doubles
FLAC encode + XADD work in a single process. Options, in preference order:

1. **Two simulator apps × 500 devices** (each `min=max=1`). Needs a small code
   change: a `SIM_DEVICE_PREFIX` (or index offset) env so the two fleets get
   disjoint device ids. Clean, stays within measured per-process load, and the
   second app is a copy of `simulator.tf` (count-gated, like the bridges).
2. **Single app at 4 vCPU / 8 Gi, `SIM_FLEET_SIZE=1000`.** No code change.
   Risk: a single process may not sustain 200 encodes+XADDs/s (GIL, even with
   numpy/soundfile releasing it); watch its cycle-overrun logs from ~700 up.

Decision: try option 2 first during the ramp (it's just env+resources — bump
CPU/mem when crossing ~700 sensors); fall back to option 1 if the sim logs
cycle overruns / the staggered cadence slips. If we build option 1, also
pipeline the simulator's XADDs (~10/round-trip) to halve its Redis ops.

## Ramp procedure (+50/hour)

Each step, on the hour:

```bash
# 1. step the fleet (restarts the sim replica; ~30 s gap in sim traffic is OK)
az containerapp update -g BattleLabAFTAC -n drone-audio-simulator \
  --set-env-vars SIM_FLEET_SIZE=<N>

# 2. ~10 min later, health check (see header of the script for env setup)
python3 scripts/redis_stream_check.py

# 3. post a report to the admin /pipeline page (ADMIN_REPORT_TOKEN is set live
#    on the admin app; read it via az containerapp show)
curl -s -X POST "https://<admin-fqdn>/api/pipeline/report" \
  -H "Authorization: Bearer $ADMIN_REPORT_TOKEN" -H "Content-Type: application/json" \
  -d '{"fleet": <N>, "status": "<ok|watch|paused>", "note": "<one-liner>"}'
```

**Watch at every step** (all in the check script + admin /pipeline):
- per-group **lag** (the keeping-up signal) — alarm at 60 s, watch at 15 s
- **trim-vs-delivery** (the script's DROPPING check) — any hit = data loss, pause
- Redis **ops/s** (~1,600 at 500; expect ~3,200 at 1k — the C1's ceiling is the
  most likely wall), **used_memory** (< 70%), **evicted_keys == 0**, clients
- replicas-vs-max on admin /pipeline — any stage pinned at max with rising lag
  needs its max raised (obvious fix) or the ramp paused
- simulator logs for cycle overruns (staggered cadence slipping)

**Decision rule per step** (agreed 2026-06-11): if a problem appears —
1. obvious fix (raise a max, bump a min, add sim CPU, raise a maxlen): make it,
   note it in the admin report, continue the ramp;
2. not obvious: **hold fleet size** (skip the next +50), post a `paused` report
   with the evidence, investigate;
3. either way, document every change here + LLM_CONTEXT.md in the same session.

**Known walls, in expected order of appearance:**
1. **Redis C1 server load** — MEASURED at 500 sensors (Azure Monitor,
   2026-06-11): serverLoad **avg 40% / peak 58%**, ~1,500 ops/s, read+write
   ~27 MB/s avg. Linear extrapolation puts 1k at **~80% avg with peaks
   pinned** — past Azure's ~80% danger zone, so a Redis step IS expected
   during this ramp, probably around ~700–800 sensors. Decision (2026-06-11):
   - Free lever first: pipeline the validator + simulator round-trips
     (voice gate + detector already batched) — cuts ops ~20–30%.
   - Scale trigger: **serverLoad sustained > 70%**, or group lag growing while
     consumer CPU is low, or read+write approaching the C1 bandwidth cap.
   - When triggered, go **straight to P1 (Premium)**, skipping C2/C3: the
     C-tier throughput steps are uneven (C2 adds little CPU), C3 costs ≈ P1,
     and P1 buys dedicated cores (predictable p99 on shared-infra-free
     hardware), ~3× bandwidth, the clustering path for 2k+, and VNet injection
     (a likely production-accreditation requirement in Gov anyway). ~$3.5k/yr
     Gov — ~10% of a 1k-sensor system's run rate, no longer "last resort".
   - Execute at a ramp HOLD point: scaling a memory-only cache blips the
     streams (consumers reconnect, ring refills in ~1 min; detections in
     Cosmos are unaffected). Never mid-step. Confirm Gov P1 pricing first.
2. **Detector replica ceiling** — if >8 replicas again *drops* ops/s
   (connection contention, seen at 500 pre-batching), the fix is fewer+bigger
   replicas (2 vCPU) or more Redis batching, not more replicas.
3. **Archiver** — single replica, only min=max=1 consumer on the hot stream.
   It skips `origin=sim` cheaply, but watch its group lag past ~700.
4. **Env vCPU quota** — full 1k shape is ~30+ vCPU steady, rollout overlap
   ~45. Do any image/config rolls at a hold point, not while ramping.

**Pass criteria at 1,000 (hold ≥ 12 h):** all group lags ~0 sustained, zero
DROPPING hits, zero evictions, sim cycle on cadence, latency p50 within the
known infra floor **at saturated 1k load** (~1.2 s; the goal at that scale isn't
sub-second).

> Note: this ~1.2 s is the **saturated-1,000-sensor** floor, not steady state. At
> normal production load the pipeline runs **sub-second end-to-end** — ~0.65 s mean
> (p95 ~0.74 s) data-in → detection delivered to the warfighter.

**Revert after the test:** `simulator_enabled=false` + targeted apply; restore
the steady-state shape (see the snapshot warning above for current values) via
`az containerapp update` + tfvars edit in the same change.

## Out of scope for this test
- Archive cost: `ARCHIVER_SKIP_ORIGINS=sim` stays — sim audio is never blobbed.
- The tak_publisher reclaim gap (drop sink; tracked separately, pre-TAK).
