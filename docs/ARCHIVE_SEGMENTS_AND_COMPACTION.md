# Archive segments and compaction

Status: **proposed**. Written 2026-08-10 after measuring the gov archive path in
production. Nothing here is implemented yet.

## Summary

Split the live detection path from durable archival, write archive audio as
append-only segments, and compact each window once at its boundary.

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
live path      decode -> admit to Redis -> ack            (~2-3s, no lease)
archive path   decode -> append segment blob              (~1 small PUT)
compaction     at window boundary + grace: read segments,
               merge once, write canonical window, delete segments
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

## Decisions required

### D1. When may the queue message be acked?

Today `_ACKABLE_STATES = {raw_archived, raw_deleted}` — a message is held until
the audio is archived *and* the raw source is copied to raw-recovery.

**Proposal:** ack once the segment is durably written, with a new ledger state
between `decoding` and `archive_committed`. This is safe specifically because
**the landing blob is retained until `raw_archived`**, so a crash before
compaction loses nothing: the reconciler re-lists the container and re-enqueues.

This is a real invariant change and must be deliberate. The alternative — hold
the message until compaction — is not viable: `FINALIZER_QUEUE_VISIBILITY_S` is
900, exactly one window, so a worker would race its own redelivery.

### D2. What do readers see mid-window?

`audio_catalog` currently points at one blob per window. Between segment writes
and compaction a window is N objects.

**Proposal:** the catalog row is written at compaction, and the in-progress
window is served from segments by readers that opt in. Affects QST,
`/availability`, and `repos/flyby_audio.py`. Simplest correct version: readers
see a window only once compacted, and the newest window lags by the grace
period. Needs sign-off because it changes freshness for the admin UI.

### D3. Late arrivals and re-compaction

The window boundary is not the end of arrivals. SH010 and EJ0B8 hours kept
growing for hours after their nominal close, which is why the earlier gap
analysis kept finding "partial" hours that later filled in.

**Proposal:** compact at `window_end + grace`, and make compaction
**re-runnable** — if segments appear after a compaction, the next pass merges
them into the existing canonical object. Compaction must therefore be
idempotent, and it must not assume it is the first to run for a window.

### D4. Compactor ownership and failure

**Proposal:** the compactor takes a per-window lease (contention is now once per
window, not once per burst), and always **compacts then deletes** — never
delete-then-compact. A crash mid-compaction leaves the segments intact and the
next pass repeats the work harmlessly.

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
