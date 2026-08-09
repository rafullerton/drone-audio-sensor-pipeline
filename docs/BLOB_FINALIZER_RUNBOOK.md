# Blob Finalizer operations and cutover runbook

## Repository defaults and deployment gate

The repository defaults remain inert. Do not infer any environment's live state
from these defaults; inspect the running revision, environment variables, queue
depth, and saved Terraform plan before an operational change:

```hcl
blob_finalizer_infrastructure_enabled = false
blob_finalizer_mode                   = "disabled"
blob_finalizer_storage_auth_mode      = "managed_identity"
blob_finalizer_source_allowlist       = []
blob_finalizer_eventgrid_enabled      = false
blob_finalizer_delete_landing_enabled = false
blob_finalizer_delete_source_allowlist = []
blob_finalizer_delete_hold_container_name = "raw-delete-hold"
blob_finalizer_delete_hold_after_days = 7
archiver_blob_source_skip_enabled     = false
archiver_blob_source_allowlist        = []
gov_worker_management_enabled         = false
gov_blob_consumption_paused           = false
gov_source_delete_enabled             = false
```

Do not build, apply, enable a trigger, change a live archiver skip setting, or
delete/tier a landing source until the design, test evidence, cost evidence,
and this rollback plan have been reviewed and the user gives a separate,
explicit deployment authorization. A prior request to implement the design is
not deployment approval.

Known Azure bootstrap constraints:

- `Microsoft.EventGrid` is not registered in the subscription. Keep
  `blob_finalizer_eventgrid_enabled=false`; the bounded source scanner is the
  authoritative missed-trigger path and Event Grid is only an optional
  duplicate accelerator; and
- the current resource-group identity cannot create the required role
  assignments for Blob, Queue, or ACR pull.

For the current limited-privilege deployment, explicitly set
`blob_finalizer_storage_auth_mode="account_key"`. This uses ARM-listed account
keys for Blob/Queue clients and ACR admin credentials, and creates no Blob,
Queue, or ACR ARM role assignments. The dedicated managed identity and Cosmos
SQL roles remain mandatory; never put Cosmos keys, storage keys, connection
strings, or SAS tokens in tfvars. Event Grid registration is unnecessary while
its optional trigger remains disabled.

## Non-negotiable completion contract

The source-processing ledger and Cosmos `audio_catalog` have different jobs:

- the ledger is an operational journal for source identity, leases, expected
  hours/events, retry progress, SOH history, quarantine, raw-recovery proof,
  and any generation-fenced delete-hold/landing-cleanup proof;
- the stable manifest plus referenced immutable FLAC proves the canonical audio
  bytes; and
- Cosmos DB `audio_catalog` remains the authoritative discovery index used by
  Admin, QST, replay, tier-sync, and other readers to find canonical audio.

The ledger must never be queried as a replacement availability index. In
`active` mode the shared `ArchivePublisher` requires a fenced `audio_catalog`
upsert for the stable logical device/hour identity while the manifest revision
is still current. Only after that call succeeds may the finalizer record the
hour proof and advance toward completion. Therefore:

- a catalog error, disabled catalog client, stale manifest revision, missing
  stable identity, or mismatched transaction/path leaves the source retryable;
- the queue job remains unacknowledged and the landing/recovery representation
  is retained; and
- operators must never manually force the ledger terminal or ACK the queue to
  clear a Cosmos incident.

`shadow` deliberately never updates production Cosmos. Account-key shadow
writes only to the protected `audio-shadow` container in the isolated copied
source account named by `blob_finalizer_shadow_account_source_alias`; it never
receives the production archive account key. It disables catalog/SOH
publication and has only a read-only `audio_catalog` Cosmos role so it can
follow the authoritative historical hourly/15-minute partition layout. A
shadow source is comparison evidence, not discoverable production audio.

## Trigger and source-reconciliation contract

Every non-disabled deployment must enable periodic source reconciliation or
the optional Event Grid trigger; current Gov deployment uses reconciliation.
The scanner lists all allowlisted containers without an age cutoff and emits
only full immutable jobs containing account, container, name, alias, size,
ETag/version, and upload time. Missing generation, size, timestamp, Blob list,
Cosmos, or Queue evidence stops the page without advancing its continuation.
For a source declared `generation_protection="versioning"`, the same bounded
scan includes current, prior, and soft-deleted Blob versions; every immutable
version is queued independently. A current-name-only scan is not acceptable,
because it would leave the protected overwritten generation undiscovered.

Each generation has a durable Cosmos dispatch document. A short conditional
claim fences concurrent replicas before enqueue. Successful sends are
suppressed for the configured retry-after window; failed sends release the
claim, and a crash before release becomes retryable after the claim TTL. This
keeps periodic scans from amplifying a multi-hour pending source into an
unbounded immediate queue flood while retaining a later safety-net retry.
Event Grid and legacy dispatcher messages remain safe immutable duplicates.

The legacy dispatcher uses a seven-day Redis enqueue marker, long enough to
cover the observed source backlog instead of expiring near the one-hour boundary.
The worker deletes only the queued ETag/version generation. It releases that
generation's marker only after conditional source deletion and queue ACK both
succeed. A failed delete or ACK retains the marker for safe retry; source
retention mode intentionally never releases it.

## Proof required before a queue ACK

For an active, successfully archived source, reconcile all of the following:

1. The source generation is bound to account/container/blob plus ETag or
   version, size, and SHA-256.
2. The ledger's deterministic per-hour interval identities, counts, and sample
   totals derived from the source descriptor exactly match the complete decode.
   Every expected channel/archive partition then has a disposition. A committed
   partition has its manifest path, stable catalog identity path, transaction
   ID, and audio SHA-256; an intentionally omitted partition reconciles every
   interval under the approved voice policy. A short same-hour iterator is not
   completion evidence.
3. The online stable manifest references an existing immutable FLAC whose
   downloaded SHA-256 and interval/sample totals match the proof.
4. The stable `audio_catalog` document has the unchanged legacy document
   identity and partition key, and its `blob_path` and
   `archive_transaction_id` match the current manifest revision.
5. Normalized SOH is present in Cosmos history and represented in the canonical
   manifest under the existing schema. Historical SOH has not regressed Redis
   latest state.
6. Every live-eligible event is either idempotently published to Redis or has
   durably expired into archive-only disposition. Historical/invalid-time data
   was never bulk-loaded into Redis.
7. The restricted raw-recovery object exists and its length, ETag, and SHA-256
   have been verified and recorded.
8. If landing cleanup is disabled, the terminal ledger state is `raw_archived`.
   If cleanup is enabled, the current canonical Blob/manifest, `audio_catalog`,
   nonempty SOH in both Cosmos and the canonical manifest, source-coverage
   receipt, and recovery proof have been revalidated; an exact-generation ZIP
   has been checksum-verified in `raw-delete-hold`; and only the matching source
   generation has been conditionally deleted before state becomes `raw_deleted`.

Queue ACK proves the terminal ledger/recovery state; it does not replace any of
the canonical/catalog checks above. If the worker crashes after terminal state
but before ACK, redelivery may fast-ACK the same immutable source. It must not
republish audio or detection work.

## Stage 0: repository and plan review

Before any Azure mutation:

1. Verify all archiver, finalizer, gov-receiver, Redis/Azurite integration, and
   Terraform validation tests are green at the exact candidate commit.
2. Record peak RSS for a representative hours-long, multi-channel ZIP and prove
   it stays within the 2-vCPU/4-GiB Container App limit with margin.
   The deployed bounds are a 6-GiB source spool within Container Apps' 8-GiB
   ephemeral-storage allowance and 256 MiB decoded PCM per canonical partition;
   do not raise either without a new disk/RSS measurement and rollout review.
3. Pin the finalizer image with `@sha256:<digest>`; mutable tags are forbidden.
   For a live-gov cutover, also build/test one receiver image containing the
   strict `RECV_BLOB_CONSUME_ENABLED` gate, pin its digest, and put that exact
   reference in `gov_receiver_blob_consume_gate_approved_images`.
4. Inventory every source producer, poller, lifecycle policy, script, and human
   process that can delete/move a landing ZIP. Disable or explicitly attest each
   external deleter.
5. Import/adopt the source account's singleton lifecycle policy. The reviewed
   replacement may tier the landing prefix to Cool, but must contain no Archive
   or delete action for pending sources.
6. Prove immutable-generation recovery for every active source. Set
   `generation_protection="versioning"` only after Blob versioning and absence
   of version-deletion rules are verified; set `"write_once"` only after unique
   object naming plus producer/RBAC controls make overwrite and deletion
   impossible. ETag checking without either contract is a hard stop.
7. Resolve/import every pre-existing stateful resource. A plan that proposes to
   replace/destroy a landing account, recovery account/container, queue, ledger,
   identity, or archive container is a hard stop.
8. Confirm the saved plan keeps both stream archivers universal:
   `ARCHIVER_BLOB_SOURCE_SKIP_ENABLED=false` and an empty skip allowlist.
9. For `account_key`, verify the plan creates no
   `azurerm_role_assignment.blob_finalizer_*` instances, uses ACR admin auth,
   leaves both source-deletion flags false, and targets the isolated shadow
   account rather than the production archive account.

Keep the full Terraform plan scoped and saved. The existing state contains
unrelated drift, so never run an unreviewed full apply. Account-key plans and
state contain secrets even when normal CLI output redacts them: create plans in
a mode-`0700` temporary directory, keep each plan mode `0600`, and never commit
or copy one into a shared workspace.

## Stage 1: disabled infrastructure

After explicit authorization for this stage, create/import the stateful plane
with `blob_finalizer_infrastructure_enabled=true` and
`blob_finalizer_mode="disabled"`. Keep both source and archiver skip allowlists
empty. Verify:

- the source ledger is partitioned by `/source_key` and has no default TTL;
- recovery, quarantine, delete-hold, queue, shadow, and identity resources have
  `prevent_destroy` where declared;
- landing, recovery, quarantine, and shadow data have no age-delete lifecycle;
- the recovery-account lifecycle policy has exactly one enabled rule, matching
  only `raw-delete-hold/` block Blobs; it deletes base blobs, prior versions,
  and snapshots only after their respective lifecycle age exceeds the
  configured threshold of at least seven days;
- account-key mode has zero Blob/Queue/ACR ARM role assignments and the
  managed identity retains only the required Cosmos roles;
- no source, recovery, or publication connection-string secret is injected
  while the finalizer is disabled; and
- there are zero finalizer replicas and, while
  `blob_finalizer_eventgrid_enabled=false`, no Event Grid delivery.

Once created, pause with mode `disabled`; do not turn the infrastructure count
back off, which would propose destroying the stateful plane.

## Stage 2: shadow

Shadow requires a small, explicit source-alias allowlist, an immutable image,
retention-only lifecycle ownership, and all source deleters disabled. It must
read an isolated copied source whose alias is marked `shadow_copy=true`; the
known live `govinboundmchmr/inbound` source is unconditionally rejected in
shadow. Keep:

```hcl
blob_finalizer_storage_auth_mode       = "account_key"
blob_finalizer_grant_acr_pull          = false
blob_finalizer_mode                    = "shadow"
blob_finalizer_cutover_approved        = false
blob_finalizer_shadow_account_source_alias = "aws-backfill"
blob_finalizer_delete_landing_enabled  = false
blob_finalizer_archive_recovery_enabled = false
blob_finalizer_reconcile_enabled        = true
blob_finalizer_eventgrid_enabled        = false
blob_finalizer_archive_hole_window_seconds = 3600 # source-specific attestation
blob_finalizer_archive_non_owa_hole_window_seconds = 3600 # quad/hold
blob_finalizer_archive_partition_cutover_ms = 1786096800000 # when applicable
blob_finalizer_archive_post_cutover_window_seconds = 900    # when applicable
archiver_blob_source_skip_enabled      = false
archiver_blob_source_allowlist         = []
```

The selected `aws-backfill` alias must be allowlisted, marked
`shadow_copy=true`, and point at the isolated `awsbackfillmchmr` account. The
finalizer receives that account's key for both source reads and `audio-shadow`
publication, plus separate queue and recovery keys. Confirm the Container App
revision has secret references for all four required connection-string
variables but does not reveal their values. The production archive key must be
absent. Keep `blob_finalizer_shadow_account_source_alias` configured after
cutover so Terraform never tries to remove the additive `prevent_destroy`
container.

The example partition values are the reviewed AWS/OWA history: hourly before
`2026-08-07T10:00:00Z`, then 15-minute. That cutover applies only to trusted OWA
routing. Quad and hold pure holes use the separate non-OWA setting (3600 for
the current reader contract). Use `cutover=0` and `post_cutover=0` for a source
with one OWA layout. An enabled worker never infers a pure catalog hole from its
current stream default; both OWA and non-OWA policies must be explicit.

Cosmos `audio_catalog` remains the authoritative discovery index. Before a
publisher creates a canonical revision, it also creates or validates the
immutable operational write fence
`manifests/<origin>/<device>/<YYYY/MM/DD/HH>.partition.json`. The marker is
write-once and records only the selected 900- or 3600-second family; it is not a
reader index and never substitutes for the required Cosmos row. On a catalog
hole, the first atomic marker create wins; stream intake/recovery adapts its
bucket width to that winner and the finalizer persists the same winner in its
source plan. A marker/catalog mismatch, or hourly and quarter-hour catalog rows
in the same clock hour, fails closed while source/outbox data remains retained.

Do not enable ACTIVE while any old stream-archiver or finalizer replica that
does not honor this marker is still running. Roll the marker-aware archiver
images first, drain and verify every prior revision is gone, and only then start
an ACTIVE finalizer. The live inventory currently has eight mixed device-hours:
MV12A hours 00/01/02 on 2026-08-07; MV28A, MV30A, and MV38A hour 11 on
2026-08-07; MV36A hour 12 on 2026-08-07; and MV13A hour 10 on 2026-08-08.
Every one is an intentional fail-closed case requiring manual archive/catalog
consolidation; never auto-select one family or delete either copy.

For each shadow source, capture evidence that:

- multi-channel and cross-hour paths, FLAC behavior, manifest JSON/SOH, voice
  omission, overlap merge, and stable logical identities match golden output;
- all-historical intervals cause zero Redis `XADD`s and mixed-age sources admit
  only intervals still within 30 minutes at publication time;
- Redis admission stays within configured rate, batch, in-flight, and consumer
  headroom bounds;
- a worker restart resumes hourly and event progress without duplicates;
- a pre-deployment/older landing Blob is discovered by the bounded scanner,
  repeated scans are durably suppressed, and a failed send retries;
- failures at download, decode, hour publication, catalog simulation, recovery
  copy, and queue ACK retain a full-fidelity source; and
- the source ledger and recovery checksums reconcile to zero missing/duplicate
  intervals.

Shadow reads production `audio_catalog` only to select an existing historical
partition family. Perform publication parity as an offline comparison of the
would-be canonical document against the existing publisher's golden document,
and verify the identity has the built-in Cosmos Data Reader role only. The
absence of a production catalog write in shadow is expected, not an error.

## Stage 2.5: transfer ownership of the live gov source

Do this only after shadow parity passes and while the finalizer remains
`disabled`. The old worker is a second independent consumer, so disabling only
the dispatcher poller or only source deletion is unsafe.

1. Set `gov_worker_management_enabled=true` in the disabled bootstrap config and
   import the existing app at `azurerm_container_app.gov_worker[0]`. Stop if the
   plan creates, replaces, or destroys `drone-audio-gov-worker`.

   ```bash
   GOV_WORKER_ID='/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.App/containerApps/drone-audio-gov-worker'
   terraform import -var-file="$FINALIZER_TFVARS" \
     'azurerm_container_app.gov_worker[0]' "$GOV_WORKER_ID"
   ```

2. With `gov_blob_consumption_paused=false` and
   `gov_source_delete_enabled=false`, set `gov_receiver_image` to the
   reviewed `@sha256` reference and include the exact same reference in
   `gov_receiver_blob_consume_gate_approved_images`. Apply only the saved plan
   that rolls both dispatcher and worker to this Terraform-owned image. Verify
   both revisions run the digest and reject a strict-gate startup test with an
   invalid Boolean value.
3. In a separate saved plan set `gov_blob_consumption_paused=true`. Terraform
   sets dispatcher poll plus Blob consumption false, sets the worker's consume
   and delete gates false, removes its scaler, and forces `min_replicas=0`.
   The direct HTTP endpoint on the dispatcher remains available.
4. Verify there are no old worker/dispatcher revisions consuming Blobs, no live
   worker replicas, and no outstanding legacy queue visibility leases. Do not
   purge the legacy queue or remove landing Blobs. The finalizer and its scanner
   depend on both managed app updates, but keep finalizer mode disabled until
   this runtime drain evidence is recorded.

The active live-gov plan is rejected unless all of the above configuration is
present. A mutable tag, unapproved digest, unmanaged worker, or unpaused legacy
consumer fails closed.

## Stage 3: active publication with universal archiver retained

This stage needs a new explicit approval after shadow evidence is reviewed. Set
active mode and `blob_finalizer_cutover_approved=true` for the same small source
allowlist, but keep stream-archiver blob-source skip disabled. Initially keep
landing deletion and recovery Archive tiering off.

If that allowlist contains the known live gov source, retain
`gov_worker_management_enabled=true`, the approved pinned receiver image, and
`gov_blob_consumption_paused=true`. Do not run the legacy consumer and finalizer
against the same landing container concurrently.

Every active source must also use a reviewed `versioning` or `write_once`
generation-protection contract. `unverified` fails the Terraform plan; do not
waive this because the Queue job contains an ETag.

In account-key mode, active publication switches the publication connection
string from the isolated shadow account to the production archive account; the
identity continues to provide `audio_catalog` and SOH access through Cosmos
roles. Keep `blob_finalizer_delete_landing_enabled=false` and
`gov_source_delete_enabled=false` for this deployment. Before expanding, prove
for every canary source:

- the current stable manifest/revision checksum is valid;
- the authoritative `audio_catalog` row matches its transaction and revision;
- the finalizer ledger reaches terminal only after those writes and verified
  raw recovery;
- no reader needs ZIP, shadow paths, ledger documents, or a new manifest field;
  and
- queue redelivery is idempotent.

Run continuous source-to-hour-to-catalog reconciliation during the canary. Any
missing, stale, duplicate, or mismatched catalog row stops expansion even when
the FLAC exists.

## Stage 4: allowlisted archiver skip

Enable `ARCHIVER_BLOB_SOURCE_SKIP_ENABLED=true` only for a non-empty subset of
the already-active finalizer allowlist. The trusted Redis entry must have:

- `archive_mode=blob_source`;
- an exact allowlisted source alias;
- structural `account/container/blob@generation` identity; and
- a 64-hex-character source SHA-256.

Missing, invalid, disabled, or unknown routing always falls back to
`archive_mode=stream`, which creates the normal durable outbox. Expand one alias
at a time while reconciling finalizer jobs, manifests, `audio_catalog`, Redis
consumer lag, and both archiver PEL/outbox sets.

Only after a separate retention approval may landing deletion and verified
recovery Archive tiering be enabled. Keep the proof-gated cleanup switch off
until the next stage's canary evidence is complete.

## Stage 5: proof-gated landing cleanup with seven-day safety copy

The cleanup safety copy is not `raw-recovery` and is never quarantine. It is a
second, temporary copy of the exact immutable source generation in the private
`raw-delete-hold` container in the existing recovery account. The finalizer
uses the same `recovery-connection-string` Container App secret for both
containers; this stage must not add Blob RBAC/ABAC assignments, a managed-
identity Blob grant, or another credential.

Before enabling `blob_finalizer_delete_landing_enabled`, inspect the saved
Terraform plan and prove all of the following:

- `FINALIZER_DELETE_HOLD_CONTAINER=raw-delete-hold` is present and the container
  is private and protected from destroy;
- the recovery-account singleton management policy matches only
  `raw-delete-hold/` block Blobs; it deletes base blobs, prior versions, and
  snapshots only after their respective lifecycle age exceeds
  `blob_finalizer_delete_hold_after_days`, whose validated minimum is seven
  days. `raw-recovery` and `quarantine` are absent from every delete filter;
- account versioning plus 30-day Blob/container soft delete remain enabled as
  defense-in-depth. Lifecycle eligibility starts only after age exceeds seven
  days, and asynchronous execution can lag one or more policy runs; and
- the running image enforces fresh canonical Blob/manifest, matching
  `audio_catalog`, nonempty SOH in both Cosmos and manifest, committed-only hour
  dispositions, source-coverage receipt, verified raw recovery, verified
  delete-hold checksum/length, and ETag/version-fenced source deletion.

Canary one immutable generation first by setting
`blob_finalizer_delete_source_allowlist` to that generation's exact source
ledger `source_key`. A Blob name is mutable and is never a cleanup selector.
Keep the literal `"*"` out of the allowlist until the single-key canary passes;
only then may `["*"]` be reviewed to select the fully verified backlog.

Record the landing object identity, source ledger key, delete-hold
ETag/length/SHA-256, source conditional-delete result, ledger `raw_deleted`
transition, and queue ACK. Restore the ZIP from `raw-delete-hold` in a
non-production destination as acceptance evidence, then confirm later daily
lifecycle evaluation removes the hold base Blob, prior versions, and snapshots
without touching either durable raw container. A missing/empty SOH record,
`policy_omitted` hour, stale canonical/catalog revision, missing source-coverage
receipt, hold-copy mismatch, or conditional-delete conflict must retain the
landing ZIP and leave the job retryable. Never age-delete landing data to clear
the backlog.

## Monitoring and incident response

Alert on:

- oldest queue age, dequeue count, visibility-renewal failures, poison jobs,
  reconciliation cursor progress, dispatch suppression/expiry, and list/send
  failures;
- ledger states/age, expired worker leases, ETag conflicts, and sources without
  terminal raw-recovery proof;
- expected versus committed hours/events and voice-policy omissions;
- stable-manifest/revision checksum or sample/interval reconciliation failures;
- missing/stale `audio_catalog` rows, transaction/path mismatches, and catalog
  write latency/errors;
- SOH history failures or attempted Redis latest-state regression;
- Redis publication rate/in-flight ceilings and detector/validator/voice lag;
- landing objects lacking ledger jobs, recovery/delete-hold objects lacking
  ledger proofs, delete-hold objects older than the lifecycle window, and
  lifecycle-policy drift (especially any delete filter outside
  `raw-delete-hold/`); and
- any landing delete attempted before verified recovery and terminal state.

Failure handling is retention-first:

- Cosmos unavailable or catalog mismatch: stop/slow intake, leave the job
  unacknowledged, retain landing/recovery, repair Cosmos access, and retry the
  same source. Do not synthesize a terminal ledger record.
- Redis/headroom unavailable: recheck timestamps; newly expired events become
  archive-only, while canonical publication and recovery continue safely.
- Invalid/hostile ZIP: quarantine with an immutable checksum and durable ledger
  proof; do not age-delete it.
- Recovery copy/tiering failure: retain the verified landing or Hot/Cool
  recovery object and retry. Archive-tier cost savings never justify deletion.
- Delete-hold copy/checksum or conditional source-delete failure: retain the
  landing generation, do not record `raw_deleted`, and retry from the durable
  proof state. Never bypass the hold because durable raw recovery also exists.
- Catalog reconciliation later finds drift: treat the archive as undiscoverable,
  stop allowlist expansion, and repair the stable row from the still-current
  manifest under the publication fence.

## Rollback

Rollback first restores the universal stream-archiver route, then transfers the
live landing source back to the legacy consumer without overlap:

1. Set `ARCHIVER_BLOB_SOURCE_SKIP_ENABLED=false` on both archivers and clear the
   skip allowlist. Verify new Blob-derived entries take the stream/outbox path.
2. Keep all source deletion disabled and retain recovery/delete-hold objects
   while pending finalizer queue leases expire; never purge the queue or ledger.
   Leave the narrowly scoped delete-hold lifecycle policy in place.
3. Set the finalizer to `disabled` while leaving its stateful infrastructure and
   retention-only lifecycle in place. Verify its replicas and scanner are
   stopped before changing the legacy gate.
4. In a separate reviewed plan, keep the imported worker and approved pinned
   image, set `gov_blob_consumption_paused=false`, retain
   `gov_source_delete_enabled=false`, and verify the dispatcher and worker
   resume with exactly that image. Never resume them while a finalizer revision
   can still claim the same source. Re-enable legacy source deletion only as a
   separate explicit decision after canonical and recovery durability is proven.
5. Reconcile every in-flight source. A current canonical manifest plus matching
   `audio_catalog` row may be reused; otherwise let the universal archiver or a
   repaired finalizer publish it. Do not create competing unconditional writers.
6. Monitor the stream archiver PEL/outbox until the universal path is caught up.

The last deployed universal schema-v2 archiver is source commit `b80de33`, image:

```text
droneaudioacrmchmr.azurecr.us/drone-audio-archiver@sha256:f6984849cb54229bf90c4449cac7a5cac3358005192df4df8a528e9d0607dbb1
```

That digest is safe only before any partition marker has been committed. After
a marker-aware publisher has committed even one marker, disable the finalizer
and roll forward with a repaired marker-aware image; do not restore `f698`,
which does not honor the partition fence. Never restore a pre-v2 image after
schema-v2 commits exist; it also lacks the Blob lease, immutable revision,
conditional manifest pointer, and catalog fence.

## Acceptance record

Attach the following to the cutover review:

- exact commit and immutable image digests;
- test commands/results and representative peak-memory measurement;
- Redis XADD totals by `redis_published`, `archive_only_age`,
  `archive_only_invalid_time`, and `expired_while_waiting`;
- observed maximum publication rate and detector/validator/voice lag;
- source/hour/event reconciliation with zero missing or duplicate intervals;
- manifest/revision SHA and sample reconciliation;
- exact golden parity for paths, FLAC contract, manifest/SOH, and
  `audio_catalog` identity/schema/transaction/revision;
- injected-failure proof that landing or verified recovery always survived;
- recovery destination checksum proof before any landing delete;
- measured Blob, Queue, Cosmos RU, Redis, and compute usage plus revised
  monthly/yearly cost; and
- the reviewed saved Terraform plans and rollback owner/time window.
