# Archive segments and compaction

Status: **decisions settled 2026-08-10**; compactor implemented, wiring pending.
Written after measuring the gov archive path in production.

## Summary

Split the live detection path from durable archival, write archive audio as
append-only segments, and treat compaction as optional cleanup.

**The governing principle: a written segment IS the archive.** Once a segment is
written the queue message may be acked and the landing ZIP deleted. Compaction
merges segments into one object per window for read efficiency and storage cost;
nothing depends on it for correctness, so it can be changed, deferred, or run on
any cadence.

This removes a hard failure mode — detections silently stop when archiving gets
expensive — and reduces archive write amplification from a measured **90x**
(900s windows) or **214-301x** (3600s windows) to roughly **2x**.

## The problem

### 1. Every burst rewrites its whole archive window

`archiver/blobstore.py::commit_hour` is a read-modify-write under a per-window
blob lease:

> *"Merge and atomically publish an hourly generation. `flac`/`manifest` describe
> only the caller's newly flushed bucket. The existing committed generation is
> read and merged under the hour lease."*

The finalizer calls it once per landing ZIP, and each gov ZIP is a single ~4-5s
burst. So a window containing N bursts is built by N successive full rewrites.

Amplification is therefore ~N/2. Measured, not modelled:

| window | bursts | objects | stored | final | amplification |
|---|---|---|---|---|---|
| EJ0CD `04-4500` (900s) | 180 | 180 | 89.5 MB | 0.98 MB | **90.9x** |
| EP0E5 `14` (3600s) | ~560 | 560 | 1,373.6 MB | 4.73 MB | **290.4x** |
| EP0E5 `17` (3600s) | ~590 | 590 | 749.8 MB | 2.49 MB | **301.3x** |

At 3600s windows that is ~1 GB written per station-hour to store ~3 MB of audio.

Windows published as a single batch carry exactly **one** object — 17 of EJ0CD's
63 windows already do, which is the existence proof that the pipeline produces
identical audio either way.

### 2. Concurrency makes it worse, not better

All N bursts of a window contend for the same blob lease
(`blobstore.py::_hour_lease`). Raising `FINALIZER_WORKER_CONCURRENCY` to 8
produced a `LeaseAlreadyPresent` storm and cut throughput from ~9.2/s to ~0.4/s.
Cosmos was never the constraint: `blob_source_ledger` sat at 3,445 RU/s of the
5,000 serverless cap with **zero** 429s.

### 3. This is what stops detections

The finalizer is the only path from gov blobs into `audio_bursts_owa`, which the
detectors consume. Live eligibility is bounded:

```
FINALIZER_LIVE_WINDOW_MS        = 1800000   (30 min)
FINALIZER_LIVE_DEMOTION_ENABLED = true
admission.py                    if now_ms > eligible_until_ms -> EXPIRED_WHILE_WAITING
worker.py::_handoff_expired_live -> demoted to the archive queue
```

A live job publishes to Redis first, but the lane is not released until the
source reaches `raw_archived`, because `_ACKABLE_STATES = {raw_archived,
raw_deleted}`. So live throughput is `live_lanes x replicas / job_duration`, and
`job_duration` is dominated by the blob round trip.

When that pushes queue latency past 30 minutes, bursts expire on arrival and are
demoted to archive-only. The audio is preserved perfectly and **the detector
never sees it**. Nothing re-offers expired audio to the detection path.

It presents as a cliff, not a slope: at 29 minutes of latency you get every
detection, at 31 minutes you get none — while blobs keep landing and the archive
keeps filling, so nothing looks broken.

## Proposed design

```
live path      decode -> admit to Redis                   (~2-3s, no lease)
archive path   decode -> append segment blob -> catalog row
               -> ACK + landing ZIP deletable             (data is now safe)
compaction     whenever: merge segments, repoint catalog,
               delete segments                            (pure cleanup)
```

### Why this is the right shape

Per burst the archive cost becomes one small PUT with no lease and no download.
Per window there is exactly one merge. The bytes are written twice — once as a
segment, once compacted — hence ~2x, which is the floor for any design that
keeps a canonical per-window object.

It also makes window length a **product decision again** rather than a
performance lever, so 900s vs 3600s can be chosen on what readers want.

There is precedent in this repo: `archiver/blobstore.py::write_outbox` /
`delete_outbox` is the same durable-segment pattern, live on both archivers
since 2026-08-08. The gov path never adopted it.

## Decisions (resolved 2026-08-10)

The governing principle: **a written segment IS the archive.** Compaction is a
cleanup and read-efficiency step, not part of the durability lifecycle. It can be
changed, deferred, or run on any cadence without affecting correctness.

### D1. When may the queue message be acked, and the landing ZIP deleted?

**Resolved: as soon as the segment is written.** Both the ack and the landing
delete are permitted at that point.

This holds because everything the ZIP carries beyond audio is already durable
before any archive work begins:

```
668  initialize_work           work plan persisted
673  record_source_metadata    the ZIP's metadata JSON persisted
676  _write_soh                SoH heartbeats persisted
696  iter_intervals            audio decoded
740+ _publish_work             archive commit
```

So once the audio bytes are a segment blob, the ZIP has nothing left to
contribute and is disposable. Nothing waits on compaction.

### D2. What do readers see before compaction?

**Resolved: the catalog row is written at segment time, not at compaction.**

Discoverability must not depend on an optional step. Compaction later updates the
row to point at the merged object and deletes the segments. A stalled compactor
is then purely a cost and read-efficiency problem -- more objects, more storage --
never a data or visibility problem.

### D3. Late arrivals

**Dissolved.** Late data is simply more segments. Compaction merges whatever
exists whenever it runs, and `publish_hour` merges rather than replaces, so a
segment landing after a compaction is picked up by the next pass. No boundary is
load-bearing for correctness; the grace period is now only an efficiency knob
that avoids compacting a window that is still filling.

### D4. Compactor ownership and failure

**Unchanged.** A per-window lease (contention is once per window now, not once
per burst), and always **compact then delete** -- never the reverse. A crash
mid-compaction leaves segments intact and the next pass repeats the work
harmlessly.

### Raw-recovery

Retained. Reads of raw-recovery within ~8 hours of arrival are rare outside QST,
so its access pattern is cold and it should be tiered accordingly rather than
held hot. It is no longer load-bearing for the delete decision -- the segment is
-- but it remains the copy of the original bytes.

## What this does not fix

- **The reconciler enqueue rate.** It still outpaces drain; `MAX_JOBS_PER_PASS`
  was reduced 1000 -> 100 on 2026-08-10, but the residual gap is unexplained and
  is a separate investigation.
- **SH010's malformed bursts.** Its ZIPs declare contiguous 4.000s intervals but
  carry 32,768 samples (4.096s) at 8 kHz — a 768-sample overrun that makes every
  consecutive pair overlap by 96 ms, so `_dedupe_segments` discards ~55% of the
  audio. The producer should emit 32,000 samples. Compaction is, however, the
  natural place for a defensive trim-to-declared-duration, since it is the only
  step that sees a whole window at once.

## Rollout

1. Land the `_publish_work` split (PR #363) — done, behaviour-neutral.
2. Add segment writing behind a flag defaulting to today's behaviour.
3. Add the compactor as a separate pass, initially read-only (report what it
   would compact).
4. Enable on **one revision** and compare against the current one before rolling
   out. Deployments here leave the previous revision active — on 2026-08-09 an
   8-lane revision ran 36 replicas for twelve hours alongside every "rollback"
   deployed after it. Always confirm exactly one active revision.
