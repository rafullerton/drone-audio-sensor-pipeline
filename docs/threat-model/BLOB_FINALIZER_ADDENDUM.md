# Blob Finalizer threat-model addendum

## Status and scope

This addendum covers the repository's Blob/drop archive redesign. Repository
defaults are inert; deployment state must be checked in the target environment.
The Threat Dragon diagram may still describe the universal gov-worker-to-Redis
path; this document records the new trust boundaries and cutover threats that
must be reviewed before the diagram is regenerated for an approved rollout.

In scope:

- existing external landing accounts/containers and Event Grid events;
- the dedicated Storage Queue, storage account keys, queue scaler credential,
  and ACR admin credential;
- the Blob Finalizer managed identity and Container App;
- canonical and shadow Blob containers;
- the Cosmos source ledger, `soh_history`, and `audio_catalog`;
- the restricted full-fidelity recovery/quarantine containers;
- the separate temporary `raw-delete-hold` cleanup container and its
  lifecycle; and
- trusted `archive_mode=blob_source` routing between the finalizer, Redis, and
  stream archiver.

The recovery ZIP is a higher-sensitivity asset than canonical voice-filtered
FLAC because it preserves full-fidelity audio and complete source metadata.

## Trust and completion boundaries

Blob listings, Event Grid, and queue messages are untrusted routing input until
the worker maps
the exact account URL/container/blob subject to a Terraform-owned source alias.
The message cannot supply an arbitrary account URL, caller-selected alias, or
credential-bearing SAS URL.

The source ledger is a restricted orchestration journal, not the availability
index. Cosmos DB `audio_catalog` remains authoritative for finding canonical
audio. In active mode a source cannot complete or be queue-ACKed if the shared
publisher fails to write the current, fenced catalog row corresponding to the
stable manifest revision. Shadow has no production catalog/SOH write role and
never updates production Cosmos.

The only-copy invariant crosses landing, canonical, and recovery storage:

> Never ACK, delete, tier out of operational reach, or lifecycle-expire the
> only checksum-verified recoverable representation of accepted audio.

## STRIDE register

| ID | STRIDE | Severity | Threat | Required mitigation / gate | Residual status |
|---|---|---|---|---|---|
| BF-1 | Spoofing | High | A forged Event Grid/queue message selects another account, container, or source alias. | Accept only completed Blob-write APIs; require exact configured account URL, container, decoded subject, blob URL, immutable ETag/version, size, and `.zip` suffix to agree; reject credentials, ambiguous routes, and caller-supplied aliases. | Open until Azure integration evidence. |
| BF-2 | Tampering | High | A producer forges `archive_mode=blob_source` so the stream archiver ACKs audio without durable finalization. | Only a trusted server adapter stamps the field. Skip defaults off and requires exact active-finalizer alias allowlist, structural immutable source identity, and SHA-256. Missing/unknown/invalid values take the universal stream/outbox path. | Open until allowlisted canary reconciliation. |
| BF-3 | Tampering | High | A stale/missing Cosmos catalog row hides committed audio or points readers to an older revision. | Keep stable legacy catalog identity/schema. Run its conditional upsert under the shared schema-v2 hour publication fence; require the current transaction/path before ledger hour completion and queue ACK; continuously reconcile manifest-to-catalog. Never use the source ledger for discovery. | Open; active cutover gate. |
| BF-4 | Tampering | High | Concurrent finalizer/stream writers duplicate or lose overlapping-hour audio. | Reuse the one `ArchivePublisher`: renewable per-hour Blob lease, immutable content-addressed revision, pending-commit recovery, stable ETag-CAS manifest, decoded overlap reconciliation, and fenced catalog upsert. Golden parity and injected concurrency tests block cutover. | Open pending shadow evidence. |
| BF-5 | Denial of service | High | A ZIP bomb, hostile member path, huge expansion, or hours-long WAV exhausts memory/disk/CPU. | Bounded chunked download and spooling; exact member/type constraints; encrypted/path-traversal rejection; source, expanded-byte, metadata, compression-ratio, and block-decode limits; quarantine without age deletion. Size finalizer at 2 CPU/4 GiB and require representative peak-RSS evidence. | Open pending measured RSS. |
| BF-6 | Denial of service | High | A recent-tail or malformed-clock dump floods Redis and starves detector/validator/voice consumers. | Apply the 30-minute rule per interval immediately before publication; archive-only invalid/future timestamps; deterministic dedupe; token-bucket rate, batch, in-flight, and consumer-headroom bounds. Historical intervals perform zero XADDs. | Open pending live-lag canary. |
| BF-7 | Information disclosure | High | Restricted recovery/quarantine ZIPs expose full-fidelity voice, locations, and source metadata omitted from canonical FLAC. | Private storage with public access disabled; a dedicated account; Container App secret-only key injection; no normal availability/catalog indexing; access diagnostics; and explicit recovery-access, key-rotation, and retention review. Canonical voice omission never authorizes raw deletion or broader access. | Open; privacy owner review required. |
| BF-8 | Tampering | High | A queue ACK, landing delete, lifecycle rule, or Archive-tier action removes the only operational copy before canonical/recovery completion. | ETag-CAS source ledger and source lease; select deletion by one exact immutable source ledger key for canary, never by Blob name, and permit literal `"*"` only after canary acceptance; verify canonical manifest/revision/catalog/nonempty SOH, source coverage, and recovery checksum before cleanup; checksum-verify an exact-generation `raw-delete-hold` copy before generation-fenced landing deletion; active ACK requires terminal recovery/quarantine proof; shadow ACK never permits source deletion or archiver skip; no age-delete on pending/quarantine/recovery; the only raw lifecycle delete filter is the dedicated hold container, where base blobs, prior versions, and snapshots expire only after a threshold of at least seven days. | Open; policy drift must alert. |
| BF-9 | Repudiation | Medium | An operator or worker claims a source completed without reconcilable hour/event/recovery evidence. | Immutable source key plus SHA; child documents for hour/event dispositions; transaction, manifest, catalog identity, audio SHA, counters, recovery ETag/length/SHA, timestamps, owner epoch, and conditional mutations. Preserve logs and saved cutover plans. | Open pending audit-retention decision. |
| BF-10 | Elevation of privilege | High | The finalizer or queue scaler credential gains broad Blob/Cosmos access and can modify unrelated data. | Auth mode is explicit. The limited-privilege `account_key` deployment creates no Blob/Queue/ACR ARM roles, keeps Cosmos on its dedicated identity, exposes keys only for allowlisted source and dedicated queue/recovery accounts, and publishes shadow output with the isolated source-account key instead of the production archive key. The delete-hold container reuses the existing recovery account-key secret and adds no role or credential; `prevent_destroy`, scoped saved-plan review, and key rotation are required. | Open; account keys retain account-wide data-plane privilege. |
| BF-11 | Information disclosure | High | SAS tokens or account credentials leak into Redis, the ledger, logs, queue payloads, Terraform state, or saved plans. | Reject SAS/credential-bearing URLs and queue payloads; accept only validated AccountKey connection strings from Container App secret references; never place literal secrets in tfvars or outputs; mark composed values sensitive; encrypt/restrict remote state; create saved plans only as mode-0600 temporary files; and review logs for secret redaction. | Open pending state/log access review. |
| BF-12 | Tampering | Medium | A historical SOH packet overwrites newer operational sensor state or diverges between history and the manifest. | Normalize once; idempotently write Cosmos history and canonical manifest; update `sensors:soh`, audio liveness, and gov metadata only with timestamp-CAS. Active completion requires SOH publication; shadow cannot write production SOH. | Open pending mixed-age parity. |
| BF-13 | Denial of service | High | Periodic full-container scans or multiple replicas amplify one long-running source into an unbounded duplicate queue. | Bound list page, examined Blobs, and accepted jobs per pass; persist one per-generation Cosmos dispatch claim before enqueue; suppress successful sends until retry-after; release failed sends and recover abandoned claims after TTL. Event Grid is an optional immutable duplicate, not the sole discovery path. | Open pending canary queue-rate evidence. |

## Deployment gates derived from this review

- Retention-only source lifecycle must be imported/adopted before shadow; no
  external source deleter may remain active.
- Shadow must remain isolated from canonical Blob and production Cosmos roles.
- Active requires exact manifest/FLAC/SOH/catalog golden parity, failure
  injection, real Redis+Azurite restart coverage, representative peak memory,
  and a reviewed rollback to the universal schema-v2 archiver.
- Archiver skip is a later, subset allowlist gate. It is never enabled merely
  because the finalizer exists.
- Recovery Archive tiering and landing deletion are later explicit decisions;
  raw recovery deletion is not currently exposed.
- Landing deletion starts with one exact immutable source ledger-key canary.
  Mutable Blob names never select cleanup; literal `"*"` is allowed only after
  the canary's restore, deletion-receipt, and ACK evidence passes review.
- The recovery-account age-delete policy matches only `raw-delete-hold/` and
  covers base blobs, prior versions, and snapshots after a minimum seven-day
  threshold; `raw-recovery` and `quarantine` remain outside every delete filter.

See [`../BLOB_FINALIZER_RUNBOOK.md`](../BLOB_FINALIZER_RUNBOOK.md) for the
operational proof and rollback sequence.
