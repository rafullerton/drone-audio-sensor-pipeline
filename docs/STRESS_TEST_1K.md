# 1,000-sensor stress test — plan + runbook

Goal: ramp the simulator fleet 500 → 1,000 (~200 bursts/s) at **+50 sensors per
hour**, watching for the point where any stage stops keeping up, and prove the
pipeline holds (or find and fix what breaks). Cost is explicitly not a
constraint — this is a test tool.

## Already done (2026-06-11, live + in TF)

| Change | Value | Why |
|---|---|---|
| `audio_bursts` MAXLEN (`AST_SINK_MAXLEN`) | 2000 → **6000** | retention at 200 bursts/s: 10 s → ~30 s; a consumer stall no longer trims undelivered bursts immediately |
| `audio_bursts_raw` MAXLEN (`INGEST_REDIS_MAXLEN` + `SIM_REDIS_MAXLEN`) | 2000 → **6000** | same margin on the pre-gate stream; **both** producers must agree — the lowest maxlen wins the trim |
| detector max | 10 → **16** (min 6) | was pinned at max=10 during the 500 run |
| ast-filter max | 10 → **14** (min 6) | 9 of 10 active at 500 |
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
3. either way, document every change here + CLAUDE.md in the same session.

**Known walls, in expected order of appearance:**
1. **Redis C1 ops/s** (~3,200 needed at 1k vs ~1,600 at 500 observed; the
   500-run plateaued ~1,100 before the detector was batched). Mitigations:
   pipeline the validator + simulator round-trips (ast_filter + detector are
   already batched); then scale C1 → C2 (do it at a hold point, not mid-step —
   scaling a memory-only cache can blip the streams).
2. **Detector replica ceiling** — if >8 replicas again *drops* ops/s
   (connection contention, seen at 500 pre-batching), the fix is fewer+bigger
   replicas (2 vCPU) or more Redis batching, not more replicas.
3. **Archiver** — single replica, only min=max=1 consumer on the hot stream.
   It skips `origin=sim` cheaply, but watch its group lag past ~700.
4. **Env vCPU quota** — full 1k shape is ~30+ vCPU steady, rollout overlap
   ~45. Do any image/config rolls at a hold point, not while ramping.

**Pass criteria at 1,000 (hold ≥ 12 h):** all group lags ~0 sustained, zero
DROPPING hits, zero evictions, sim cycle on cadence, latency p50 within the
known infra floor (~1.2 s; don't chase sub-second).

**Revert after the test:** `simulator_enabled=false` + targeted apply; restore
steady-state shape (ast 2/6, detector 2/6, validator 2/4, resampler 1/3,
maxlens 2000 — the values in the tfvars comment) via `az containerapp update`
+ tfvars edit in the same change.

## Out of scope for this test
- IoT-side SoH for sim sensors (S1×1 only covers ~278 devices; sim runs
  `SIM_MGMT_MODE=local`).
- Archive cost: `ARCHIVER_SKIP_ORIGINS=sim` stays — sim audio is never blobbed.
- The tak_publisher reclaim gap (drop sink; tracked separately, pre-TAK).
