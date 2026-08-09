# Blob Finalizer

The Blob Finalizer is the durability adapter for audio that already arrives as
an immutable ZIP in Azure Blob Storage. It stream-decodes bounded blocks, sends
each retained device/hour through the archiver's shared `ArchivePublisher`, and
publishes only intervals that are still inside the 30-minute live-detection
window to the existing Redis detector rings.

This component does not define a second archive format. Canonical FLAC paths,
immutable revisions, stable manifest commit pointers, manifest JSON, embedded
SOH, and the Cosmos `audio_catalog` document contract remain the archiver's
reader-facing contract.

## Durability and discovery contract

Two different records serve different purposes:

- the source ledger records internal progress, leases, recent-delivery proofs,
  hour proofs, quarantine, and the checksum-verified raw-recovery copy; and
- Cosmos DB `audio_catalog` remains the authoritative discovery index used to
  find committed canonical audio.

The ledger is never a substitute for `audio_catalog`. In `active` mode the
shared publisher requires the fenced catalog upsert for the current manifest
revision. A catalog failure leaves the hour/source incomplete, prevents queue
ACK, and retains the recoverable ZIP for retry. A queue ACK, a ledger row, or a
Blob upload by itself is not a completed canonical publication.

`shadow` mode is deliberately isolated: it writes to `audio-shadow`, has no
canonical archive or production catalog/SOH write role, and never updates
production Cosmos. Shadow output is comparison evidence only and is not
discoverable production audio.

## Modes

- `disabled`: no processing replicas or source triggers.
- `shadow`: decode and publish into the protected shadow container; retain the
  landing ZIP; keep universal Redis archival enabled.
- `active`: publish canonical audio and current `audio_catalog`/SOH records;
  optionally delete the landing copy only after verified raw recovery, durable
  completion, and a second checksum-verified temporary delete-hold copy.

All modes fail closed. `active` requires a non-empty trusted source allowlist,
required catalog and SOH publication, managed source-retention policies, an
immutable image digest, disabled external source deleters, and explicit cutover
approval in Terraform. Unknown or malformed `archive_mode` still follows the
stream archiver's universal durability path.

Raw recovery deletion is not exposed as a production option. The full-fidelity
source ZIP is copied to a restricted container, checksum-verified, recorded in
the ledger, and only then may it be tiered to Archive. Pending, failed,
quarantined, and recovery objects have no age-only delete lifecycle. A distinct
`raw-delete-hold` container is the narrowly scoped cleanup safety net: before a
proof-gated landing delete, the worker copies and verifies that exact immutable
source generation there. Azure lifecycle removes that container's base blobs
and prior versions only after each reaches the configured minimum
age of at least seven days. Its container-prefix rule does not match
`raw-recovery` or `quarantine`; 30-day soft delete remains an additional
restore window.

Landing cleanup selection is generation-specific. Every canary entry in
`FINALIZER_DELETE_SOURCE_ALLOWLIST_JSON` must be the exact immutable source
ledger key (`source_key`), never a mutable Blob name. Start with one key; use
the literal `"*"` only after that canary's delete-hold restore, deletion receipt,
and queue-ACK evidence have passed review.

## Worker flow

1. Dispatch fresh BlobCreated records from the account-key Change Feed into a
   dedicated live queue, and periodically list every allowlisted
   account/container in bounded pages on a separate reconciliation queue. The
   worker always polls live first. When explicitly enabled for a source whose
   upload time follows capture time, an already-expired priority job is sent
   durably to the archival queue before its live copy is acknowledged.
   Reconciliation enqueues a full
   name/size/ETag/version/upload-time identity. A Cosmos
   per-generation dispatch claim suppresses repeated scans across replicas and
   releases a failed send for retry. Event Grid may enqueue the same immutable
   identity as an optional, duplicate low-latency trigger; it never replaces
   version-aware reconciliation.
2. Bind the blob name plus canonical ETag and SHA-256 to a source-ledger key.
   Version ID remains the immutable download address. This makes an ETag-only
   Event Grid job converge with the scanner's ETag-plus-version job.
3. Renew queue and source leases while stream-decoding within configured
   download, expansion, member-count, compression-ratio, 6-GiB source-spool,
   and 256-MiB decoded canonical-partition limits. Oversized sources remain
   retained and unacknowledged (or checksum-quarantined for permanent source
   format failures); they never reach an unbounded hourly merge.
4. Publish canonical hours through `archiver.publisher.ArchivePublisher`.
   Cosmos remains authoritative for discovery; a write-once per-device clock-
   hour `*.partition.json` Blob only fences hourly versus 15-minute writers.
5. Write normalized SOH to history/manifest without allowing historical data
   to regress Redis latest state.
6. Admit only still-eligible intervals to Redis, with deterministic event IDs,
   rate/in-flight limits, and consumer-headroom checks.
7. Create and verify the restricted recovery copy, then durably record the
   recovery proof.
8. When landing cleanup is explicitly enabled, revalidate canonical Blob,
   `audio_catalog`, SOH, and source-coverage proof; create and checksum-verify
   an exact-generation copy in `raw-delete-hold`; then conditionally delete only
   the matching source generation.
9. In active mode, ACK the queue only when the ledger proves terminal
   recovery/quarantine, every expected hour/event is settled, and the current
   Cosmos discovery row committed. Shadow may ACK its isolated comparison job
   after shadow completion because landing deletion and stream-archiver skip
   remain prohibited; the production source itself stays retained.

The source scanner is enabled by default. Its interval, list page, examined
Blob, enqueued-job, dispatch-claim, and retry-after limits are explicit
`FINALIZER_RECONCILE_*` settings and Terraform variables. Missing size,
generation, or last-modified metadata stops the page without advancing its
continuation. A successful send is durably suppressed for six hours by default;
queue visibility redelivery is the normal processing retry, while an expired
dispatch fence permits a later safety-net enqueue. The scanner never filters by
source age, so data that predates deployment is discovered.

See [the operations runbook](../docs/BLOB_FINALIZER_RUNBOOK.md) for rollout,
reconciliation, incident handling, and rollback.

## Local verification

From the repository root, use the same Python environment as the archiver:

```bash
PYTHONPATH=.:blob_finalizer/src:archiver/src \
  python -m pytest -q blob_finalizer/tests
```

The integration test under `blob_finalizer/tests/integration/` additionally
requires real Redis and Azurite. It exercises worker restart, schema-v2 Blob
leases/CAS, mixed-age admission, source-ledger resume, canonical/catalog
reconciliation, and checksum-verified recovery.

## Deployment status

Deployment is environment-specific and Terraform-managed. Keep landing and raw
recovery deletion disabled unless their separate completion-proof acceptance
gates have been explicitly approved.
