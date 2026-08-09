# Pipeline handoff: split streaming and Blob-source archival

Use this document as the implementation prompt for the pipeline chat.

## Outcome

Keep one canonical archive/read format—hourly FLAC plus its manifest and Cosmos
catalog record—but use different durability handoffs for true streaming input
and input that already arrived as a durable ZIP in Blob Storage.

Do not deploy until the design, tests, migration evidence, and rollback plan have
been reviewed and the user explicitly authorizes deployment.

## Hard compatibility constraint: destination formats do not change

Too many downstream tools already read the archive. This redesign may change
ingestion, scheduling, recovery, and internal orchestration, but it must not
change any existing reader-facing destination contract:

- canonical audio codec/container and channel behavior;
- hourly partitioning, prefixes, paths, and blob naming;
- immutable revision layout and stable manifest commit-pointer behavior;
- manifest JSON schema, existing field meanings, and voice-gap representation;
- Cosmos `audio_catalog` document identity, partition key, schema, paths, and
  field meanings;
- SOH representation already embedded in the manifest; and
- tier/lifecycle semantics expected by Admin, QST, replay, tier-sync, and other
  readers.

The Blob Finalizer must call the same existing packaging/publication contract as
the stream archiver. Do not create a second encoder, manifest dialect, catalog
shape, or filename convention. Internal provenance, source checksums, job state,
and recovery dispositions belong in a separate operational source ledger or
restricted sidecar that normal archive readers never consume.

Any optimization that changes internal PCM flow is allowed only after golden
fixtures demonstrate identical reader-visible output. Prefer compatibility over
removing an encode/decode step in the first implementation.

## Golden rule: do not lose data if a recoverable option exists

The governing invariant is:

> Never acknowledge, delete, tier out of operational reach, or lifecycle-expire
> the only recoverable representation of accepted sensor data.

Apply it concretely:

- Maintain at least one verified, checksummed, full-fidelity durable copy across
  every state transition.
- Redis presence, a queue ACK, a Cosmos row, or a catalog entry is not proof that
  the audio content is durable.
- A canonical archive commit is proven only by its committed manifest, referenced
  immutable FLAC checksum, expected sample/interval reconciliation, and catalog
  fencing already provided by schema v2.
- Pending, partially processed, failed, unknown, and quarantined sources are
  retained. No age-only lifecycle rule may delete them.
- A source is copied/moved before its prior location is deleted; verify the
  destination checksum and durable completion record first.
- Lossy privacy treatment, including voice omission, is allowed only as the
  explicitly approved policy. For Blob/drop input, retain the full-fidelity ZIP
  in restricted recovery storage so the source remains recoverable.
- Skipping live detection for data older than 30 minutes is not permission to
  skip storage. Its audio, SOH, and source metadata still require durable
  canonical publication and raw-source recovery.
- When correctness and cost conflict, default to retention and surface the cost
  for an explicit decision. Do not silently discard to save transactions or
  capacity.

## Decisions already made

1. Redis remains the common low-latency data plane for every burst that is still
   eligible for live detection. Quad versus OWA remains detector/model routing,
   not archival routing.
2. FLAC remains the only normal archive format, using the exact existing output
   layout and metadata contracts. Admin, QST, replay, and future readers must
   not need changes or need to understand ZIP/WAV.
3. A source ZIP is full-fidelity recovery material, not a normal archive asset.
   Retain it in restricted Azure Archive storage by default after successful
   canonical publication. Deletion is an explicit, separately approved policy,
   not the default.
4. Audio older than **30 minutes** does not need live drone detection and must
   not be published to Redis. It should be converted directly to canonical
   storage.
5. Apply the 30-minute decision per audio interval, not once per ZIP. A ZIP may
   contain hours of historical data plus a recent tail.
6. Voice-classified intervals may be omitted from the canonical archive without
   a confirmed-drone exception for historical data. Represent that omission
   exactly as the current archiver does; do not introduce silence replacement,
   new gap semantics, or new manifest fields. The restricted recovery ZIP
   preserves the full-fidelity source.
7. SOH is stored in Cosmos for tools/querying and in the canonical Blob manifest
   for future recovery in both ingestion paths.
8. The schema-v2 hourly publication protections already merged in `b80de33`
   remain valid: leases, immutable revisions, ETag-conditional manifests,
   pending-commit recovery, and catalog fencing should be reused rather than
   removed.

## Why the current Blob path is wrong

Today the government Blob path effectively does this:

```text
durable inbound ZIP
  -> download the whole ZIP/WAV
  -> encode every five-second interval
  -> XADD every interval to Redis
  -> write every interval to the archiver Blob outbox
  -> decode/re-encode into hourly FLAC
  -> delete the original ZIP
```

This converts durable input into an ephemeral representation and immediately
rebuilds durability. It creates unnecessary Blob transactions, Redis pressure,
duplicate audio encoding, and Redis/outbox recovery failure modes.

Large dumps make this unsafe. One hour is 720 five-second intervals per channel;
a ten-hour, four-channel dump is 28,800 Redis entries. The current receiver also
materializes the ZIP, WAV, and decoded samples in memory and publishes them as
fast as it can.

## Target architecture

```text
TRUE STREAMING INPUT

sensor -> ingest -> Redis detector ring -> detectors
                         |
                         +-> Stream Archiver
                              -> durable bundled journal/outbox
                              -> shared Archive Publisher
                                   -> canonical hourly FLAC
                                   -> online manifest
                                   -> Cosmos audio_catalog

BLOB/DROP INPUT

sensor -> durable landing ZIP -> Blob Finalizer
                                  |-> stream-decode once
                                  |-> canonical hourly FLAC through the same
                                  |   Archive Publisher
                                  |-> normalized SOH -> Cosmos + manifest
                                  `-> only intervals still <=30 minutes old
                                      -> bounded XADD -> same detector ring

After all required work succeeds:
landing ZIP -> verified restricted recovery copy -> Azure Archive tier

Deletion is opt-in only after an explicit retention/cost decision.
```

These are two durability adapters, not two archive formats or two catalog
systems. Extract/reuse the archive-publication boundary from the current
archiver instead of duplicating its commit logic.

## Redis contract

Add trusted, server-stamped, additive fields to Blob-derived Redis entries:

```text
schema_version=2
archive_mode=blob_source
source_id=<account/container/blob@etag-or-version>
source_sha256=<sha256>
source_channel=<zero-based channel>
source_offset_samples=<offset in the source channel>
event_id=<deterministic identity>
eligible_until_ms=<captured_ms + 30 minutes>
```

For true streaming entries, stamp `archive_mode=stream`. Use
`archive_mode=none` only for an explicitly configured test/discard source.

Rules:

- The trusted ingest adapter/receiver stamps `archive_mode`; never accept it
  from a sensor header.
- Missing, unknown, or invalid `archive_mode` defaults to `stream`. The safe
  failure is extra archival work, not data loss.
- `blob_source` requires an immutable source identity and checksum. Never put a
  SAS token in Redis.
- Do not infer durability from `origin`, `transport`, device name, or Redis
  stream name. Those describe provenance/topology/model routing, not whether a
  durable source exists.
- Derive `event_id` from the immutable source identity, channel, and sample
  offset/burst index. The current random UUID and per-ZIP sequence reset are not
  retry-idempotent.
- Detectors currently ignore unknown fields, so inference/model behavior should
  remain common and unchanged.

The Redis archiver routes entries as follows:

```text
archive_mode=stream       -> establish durability, batch, and publish
archive_mode=blob_source  -> ACK without creating an outbox object
archive_mode=none         -> ACK and intentionally discard
```

The `blob_source` ACK/skip path must not be enabled until the durable source
retention and Blob Finalizer have been proven in shadow mode.

## Thirty-minute admission rule

For each interval immediately before possible Redis publication:

```text
eligible_until_ms = captured_ms + 30 minutes

if now_ms <= eligible_until_ms and timestamp is valid:
    publish through the bounded live-admission controller
else:
    archive only; never XADD
```

Requirements:

- Recheck at publication time. An interval that expires while queued becomes
  archive-only instead of creating stale Redis backlog.
- Preserve capture-time order per logical device/channel.
- Use small bounded batches and pause publication when Redis, detector,
  candidate, validator, or voice-consumer headroom is exhausted.
- Do not create a bulk Redis lane for data older than 30 minutes. If
  retrospective analysis is ever requested later, make it an explicit
  on-demand workflow over canonical FLAC rather than loading the live system.
- Missing, malformed, or implausibly future capture timestamps must not make an
  unbounded dump appear live. Archive-only or quarantine them according to a
  documented clock-skew policy.
- Record counts/bytes for `redis_published`, `archive_only_age`,
  `archive_only_invalid_time`, and `expired_while_waiting`.

## Blob Finalizer behavior

The existing Storage Queue/object job is the natural durable trigger. Change its
state machine from `download -> XADD everything -> delete -> ACK` to:

1. Identify the immutable source using name plus ETag/version and checksum.
2. Create or resume a durable source-processing ledger.
3. Stream-decode the ZIP/WAV in bounded blocks; do not `readall()` hours of audio
   or materialize every derived burst in memory.
4. Split by logical device/channel and UTC archive hour.
5. Feed the source through the same existing archive packager and Archive
   Publisher used by the stream path so output remains compatible. Internal
   decode/encode optimization is secondary and must not alter bytes, paths,
   manifest shape, or catalog semantics.
6. Publish only still-eligible recent intervals to the appropriate existing
   Quad/OWA detector ring, with deterministic identities and bounded admission.
7. Normalize SOH once, write it idempotently to Cosmos history, and embed the
   same record in the canonical manifest.
8. Commit source completion only when every expected channel/hour has a verified
   canonical manifest/catalog commit and every required recent interval has
   either completed detection delivery or expired past the live window.
9. Copy/move the landing ZIP to the restricted recovery location, verify its
   immutable identity/checksum, and write the raw-recovery completion record.
10. Only after steps 8 and 9 may the prior landing copy be deleted and the
    recovery copy tiered to Azure Archive. Raw deletion instead of retention
    requires an explicit, separately approved configuration.
11. ACK/delete the Storage Queue job only after the durable completion record.

Suggested durable source states:

```text
received
decoding
archive_partial
archive_committed
recent_detection_pending
complete
raw_archived | raw_deleted
quarantined
```

Retry must resume from the ledger and be idempotent. A crash after partial Redis
publication or after one hourly commit must not duplicate detector work or audio
in an overlapping hour.

## Canonical archive and recovery ZIP

- `audio_catalog` indexes only committed canonical FLAC revisions.
- Admin/QST/replay continue reading one format.
- Recovery ZIPs use a separate restricted container/prefix and are absent from
  normal availability queries.
- The canonical manifest retains its exact existing schema and meanings.
  Source IDs/checksums, job progress, and recovery-copy proof belong in the
  separate source-processing ledger unless an already-existing manifest field
  can carry them without changing its contract.
- Keep the source ZIP Hot/Cool while work is pending. Do not tier the only retry
  source to Azure Archive before successful canonical publication because
  automatic retry would then require rehydration.
- After success, retain the ZIP in Archive tier by default. Make retention
  duration configurable, but make deletion opt-in and separately approved.
  Include duplicate-capacity cost in the cost model rather than silently
  trading recoverability for savings.

## Voice handling

For historical Blob data, no live drone detector is required. Apply the agreed
archive policy during Blob conversion:

- classify voice outside the live Redis/drone-detection path;
- omit voice-classified intervals without waiting for a confirmed drone event;
- pass the retained intervals through the existing archive packager; and
- preserve the current FLAC and manifest representation of omitted intervals
  exactly—no silence insertion, new disposition fields, or alternate timeline
  semantics.

The restricted recovery ZIP contains the unfiltered full-fidelity source. Its
access and retention must reflect that fact; canonical voice omission must
never be used as proof that the raw recovery object may be deleted.

For recent Blob intervals, live detectors still receive the original interval.
The canonical archive may independently apply the same voice-omission policy.

## SOH and latest-state safety

Both paths must retain the same normalized SOH contract:

```text
normalized SOH -> Cosmos soh_history for query/history
               -> canonical FLAC manifest for durable recovery
```

Redis `sensors:soh` remains only the latest operational view. Historical dumps
must not overwrite a newer current record. Update Redis SOH and audio-liveness
state only through an atomic compare-and-set on the reported/captured timestamp,
or skip the latest-value update for archive-only data.

Preserve the complete source packet metadata in the durable operational source
ledger/recovery sidecar without changing the canonical manifest schema. Today
most of it exists only in the latest-value `sensors:gov_meta` Redis hash and is
lost when the source ZIP is deleted.

## Relationship to the existing batched-outbox handoff

`docs/ARCHIVER_BATCHED_OUTBOX_HANDOFF.md` now applies **only** to
`archive_mode=stream`, where Redis may contain the only cloud copy.

Do not build bundled outbox journals for `archive_mode=blob_source`; the durable
source ZIP is already that path's recovery journal. Recalculate the remaining
stream-only transaction volume after Blob traffic bypasses the outbox before
deciding the priority and bundle interval of the stream-only optimization.

Do not undo the correctness protections merged in `b80de33`. Restrict their
Redis-specific retry/outbox machinery to streaming entries while sharing the
safe hourly publication code with the Blob Finalizer.

## Safe migration

1. Add additive provenance fields and deterministic event IDs. Keep existing
   archiver behavior for every entry.
2. Add bounded/streaming ZIP decoding and a durable source ledger. Stop deleting
   a source until completion is proven.
3. Extract/reuse the existing safe hourly Archive Publisher and run the Blob
   Finalizer in shadow/dual-write mode.
4. Compare reader-visible destination outputs against golden output from the
   existing Redis archiver: FLAC behavior, paths/names, manifests, SOH, catalog
   IDs/documents, voice omission, and overlapping-hour behavior. Any contract
   difference blocks cutover.
5. Enable `blob_source` ACK/skip for a small allowlisted subset only after every
   source has a verified finalizer commit and recoverable raw source.
6. Expand gradually while reconciling source jobs, Redis groups, archive
   manifests, and catalog rows.
7. Remove Blob-origin outbox/lifecycle traffic and right-size or retire the OWA
   archiver only after producer inventory proves the remaining workload.
8. Update the cost model, architecture/data-flow documentation, threat model,
   operations runbook, and rollback instructions.

Rollback must restore the universal Redis archiver before any source can be
deleted without a finalizer commit. Unknown routing always fails back to the
stream archiver.

## Known streaming durability boundary

This redesign removes accidental loss from the Blob/drop path, but it must not
overstate end-to-end durability for true streaming input:

- the current phone uploader has finite retries and no durable local spool; and
- a Redis entry can be trimmed before the stream archiver has read and journaled
  it.

The hardened archiver protects a streaming burst after it reads the burst; it
does not protect an unread burst. Treat this as a separate follow-up requirement
for a true no-loss claim: bounded encrypted device/gateway spooling, ingress
backpressure based on archive-consumer lag, and/or a durable ingest receipt
before the producer discards its local copy. Until then, documentation and
metrics must state the actual durability boundary.

## Required tests

At minimum, cover:

- an all-historical multi-hour ZIP creates canonical FLAC but performs zero
  Redis XADDs;
- a mixed-age ZIP publishes only intervals still within 30 minutes;
- an interval expires while waiting for Redis headroom and becomes archive-only;
- multi-channel and cross-hour input produces the expected canonical assets;
- processing memory remains bounded for an hours-long ZIP;
- Redis publication is rate-limited and cannot exceed the configured in-flight
  ceiling;
- missing/future/malformed capture timestamps cannot flood Redis;
- deterministic retry after partial Redis publication causes no duplicate
  detector work;
- crash/retry after partial hourly publication causes no lost or duplicated
  canonical audio;
- overlapping ZIPs touching the same device/hour merge safely under the current
  lease/CAS publication protocol;
- voice omission produces the exact existing FLAC/manifest behavior and adds no
  new reader-facing schema;
- old SOH is written to history/manifest but cannot overwrite newer Redis state;
- any failure before completion retains the recoverable source ZIP;
- the landing ZIP is removed only after a checksum-verified restricted recovery
  copy and durable completion record exist;
- pending/quarantined/recovery ZIPs cannot be deleted by an age-only lifecycle
  rule;
- canonical voice omission leaves the full-fidelity raw recovery source intact;
- Admin/QST/replay still receive canonical FLAC paths only;
- golden compatibility fixtures prove unchanged blob paths, FLAC contract,
  manifest schema/semantics, catalog IDs/schema, and SOH representation; and
- legacy/missing `archive_mode` takes the safe streaming path.

Include an integration test with real Redis plus Azurite (or an equivalent Blob
emulator) covering a large mixed-age source, worker restart, and final recovery.

## Acceptance evidence

Before production cutover, provide:

- test results and peak-memory measurements for a representative hours-long,
  multi-channel ZIP;
- Redis XADD counts proving historical intervals never enter Redis;
- maximum live-publication rate and observed detector/validator lag;
- source-to-canonical reconciliation with zero missing/duplicate intervals;
- verified source retention across injected failures;
- checksum proof for the restricted raw recovery copy before landing deletion;
- exact reader-contract parity for canonical FLAC paths/behavior, manifests,
  SOH, and catalog rows for shadowed sources;
- measured Blob operations and revised monthly/yearly cost projection; and
- a deployment and rollback plan that identifies the last universal-archiver
  image.

## Likely implementation areas

- `gov_receiver/receiver.py` or a new focused Blob Finalizer package
- `archiver/src/archiver/` (extract/reuse safe Archive Publisher; add trusted
  routing without weakening defaults)
- shared burst/provenance and SOH helpers rather than new copies
- `infra/terraform/gov_receiver.tf`, archiver resources, source/recovery
  containers, lifecycle rules, queue/scale settings, and diagnostic metrics
- archiver/gov-receiver integration tests
- `docs/COST_MODEL.md`, data-flow/architecture docs, operations runbooks, and
  `docs/LLM_CONTEXT.md`

Do not include or modify unrelated work such as
`scripts/aws_backfill_merge.py`.
