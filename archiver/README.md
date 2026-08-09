# Hourly audio archiver

Second consumer of the Redis `audio_bursts` stream (own consumer group, so it
never competes with the detector). Batches **one hour of audio per device** into
a single FLAC blob + JSON manifest and writes them to Azure Blob Storage under a
provenance prefix. The stable manifest is the atomic commit pointer to one
immutable, content-addressed FLAC revision:

```
audio/sim/<device>/<YYYY>/<MM>/<DD>/<HH>.revisions/<sha256>.flac
audio/prod/<device>/<YYYY>/<MM>/<DD>/<HH>.revisions/<sha256>.flac
audio/manifests/<prefix>/<device>/<YYYY>/<MM>/<DD>/<HH>.manifest.json
```

The manifest is written last with an ETag compare-and-swap. A renewable
per-device/hour Blob lease covers read + merge + publish, and a durable pending
record rolls an interrupted candidate forward exactly. Readers therefore see
either the prior complete generation or the new complete generation—never a
new FLAC paired with an old/missing manifest. Legacy `<HH>.flac` archives remain
readable when their manifest exists. The Cosmos catalog update runs under that
same hour lease, so its stable row cannot regress to an older revision when two
replicas finish in reverse order. The SoH backfill script also uses the
downloaded manifest ETag and skips a concurrent live commit.

Physical revisions carry an `archive_sha` index tag. Tag search discovers both
current and retained candidate/superseded revisions; compare `archive_sha` with
the stable manifest's `_archive_commit.audio_sha256` to identify the committed
generation without rehydrating FLAC data.

Hourly batching (not one blob per 5s burst) is the call that keeps storage
transaction cost negligible — ~2.6M blobs/yr vs ~1.9B. The `sim/` vs `prod/`
split lets the Terraform lifecycle give simulator data a cheap, self-deleting
policy (Cold → delete at ~48h) distinct from real audio (Hot → Cool → Archive).

```
producers ──XADD──▶ audio_bursts ─┬─ group "detector"  ─▶ detector (memory only)
                                   ├─ group "resampler" ─▶ audio_bursts_8k
                                   ├─ group "ast"        ─▶ voice gate ─▶ voice:<msg_id> verdict (TTL)
                                   └─ group "archiver"  ─▶ THIS ─▶ Azure Blob
```

The voice gate (Silero VAD) is a **parallel** consumer of `audio_bursts`, not a
relay ahead of the detector. It writes a per-burst verdict to `voice:<msg_id>`
(keyed by the stream entry id). At **flush**, this archiver joins that verdict by
stream id and **strips a voice burst** from the blob unless a confirmed detection
landed within ±`VOICE_SUPPRESSION_SECONDS` (60s) on that device — that's where
PII (human speech) is removed. A burst with no verdict at flush is fail-closed
(treated as voice) per `ARCHIVER_VOICE_FAIL_CLOSED`.

Pre-vetted main rings such as `audio_bursts_owa` set
`ARCHIVER_MAIN_BYPASS_VOICE=true`. Redis entry ids are stream-local, so this
also prevents an OWA burst from accidentally joining an unrelated
`audio_bursts` `voice:<id>` verdict. Segment and extra rings always bypass the
voice join.

Also at flush: origins in `ARCHIVER_SKIP_ORIGINS` (default incl. `sim`) are
acked and **never archived**; origins in `AUTO_ENROLL_ORIGINS` (default `gov`)
are registered into `device_slots` as keyless token slots so they show on the
admin Registered tab. Manifests are written under a separate `manifests/`
prefix with their own lifecycle rule (Cool, never archived) so per-hour
metadata stays online. Cosmos `audio_catalog` gets one stable document per
device/hour and remains the authoritative discovery index for Admin, QST,
replay, tier-sync, and other readers. A FLAC/manifest that is absent or stale in
that catalog is not operationally complete, even if its Blob bytes exist.

`ARCHIVER_OUTBOX_ENABLED` defaults to **true**. Every kept burst is staged under
`outbox/` before its Redis ACK, then removed after its hourly archive commits or
an intentional voice-policy discard. Terraform may tier stranded outbox blobs to Cool, but never deletes
them by age: a stale blob can still be the only copy after Redis trims the
stream body, so only commit-aware archiver reconciliation (or the intentional
voice/skip policy) may remove it. Failed outbox writes and post-write ACKs are
retried every second with intake backpressure; the short
outbox-mode reclaim sweep never ACKs a trimmed PEL reference unless a readable
matching outbox object proves the audio is already durable. The proof scan
filters listing metadata first and downloads only matches. One supervised
background worker serializes canonical flush, recovery, reclaim, and
reconciliation while Redis persist-before-ACK intake continues. Deadline-based
maintenance still runs under a permanent queue backlog, no second flush task or
unbounded flush queue is created, and scans never overlap a detached flush
snapshot. Each Redis read is capped at 64, strictly below the production
100-pending safety ceiling. A failed outbox write still stops new reads and
background housekeeping until its in-memory payload is durable; an
already-running finite operation completes before that boundary is observed.
Startup likewise reclaims Redis PEL bodies before scanning a potentially large
outbox. A normal SIGTERM waits for the worker's current snapshot, drains arrivals
accumulated during it, and keeps retrying failed outbox payloads until they reach
Blob and are ACKed.

### Blob-source routing (implemented, not deployed)

The stream archiver and the Blob Finalizer share
`archiver.publisher.ArchivePublisher`. That boundary owns the existing
packager, schema-v2 Blob lease/revision/manifest commit, SOH embedding, and
fenced `audio_catalog` upsert, so the two durability adapters cannot introduce
different reader-facing formats.

Trusted Redis producers may add `archive_mode`:

- `stream` (also the default for missing, unknown, or malformed values) follows
  the normal outbox and hourly-publication path;
- `blob_source` may ACK without a stream outbox only when the feature is enabled,
  the server-stamped source alias is allowlisted, the immutable source identity
  is structurally valid, and `source_sha256` is a 64-hex digest; and
- `none` is reserved for an explicitly configured test/discard source.

`blob_source` skip is repository-default off. Terraform cannot enable it unless
the same alias is handled by an approved active finalizer. Unknown provenance
therefore creates redundant durability rather than losing the only copy.

In active mode the shared publisher treats the current Cosmos catalog write as
required. If the fenced upsert fails or no longer corresponds to the current
manifest revision, the finalizer cannot record that hour complete or ACK its
queue job; the source ZIP remains recoverable and the same publication retries.
The finalizer's separate source ledger records orchestration only and is never a
replacement discovery index. Shadow mode writes only `audio-shadow` and never
updates production Cosmos.

This redesign has not been deployed. Follow
[`docs/BLOB_FINALIZER_RUNBOOK.md`](../docs/BLOB_FINALIZER_RUNBOOK.md); deployment
requires a separate explicit user approval after shadow, cost, migration, and
rollback evidence are reviewed.

### Schema-v2 first production rollout

This is a stop-the-world format boundary across **both** archiver apps. A normal
Container Apps update can overlap revisions; do not use one for the first v2
cutover while any pre-v2 replica is running. Pre-v2 binaries neither honor the
hour lease nor follow the immutable revision pointer.

The commands below are an operator runbook, not an automatic deployment. They
require explicit production approval. First build/push one immutable v2 image,
import the existing OWA app as described in `infra/terraform/README.md`, and
apply the safe outbox lifecycle rule separately. Do not apply archiver-resource
changes yet—their environment update could create another pre-v2 revision.

```bash
set -euo pipefail
cd infra/terraform
PROD_TFVARS='<secure path to the authoritative MCHMR tfvars>'
test -r "$PROD_TFVARS"
terraform plan -var-file="$PROD_TFVARS" \
  -target=azurerm_storage_management_policy.audio \
  -out=archiver-lifecycle.tfplan
terraform show -no-color archiver-lifecycle.tfplan
# GATE: the plan may update the management policy; it must not replace or
# destroy the storage account/container or change either Container App.
terraform apply archiver-lifecycle.tfplan

RG=BattleLabAFTAC
PRIMARY=drone-audio-archiver
OWA=drone-audio-archiver-owa
STORAGE_ACCOUNT="$(terraform output -raw storage_account_name)"
ARCHIVER_REDIS_URL="$(terraform output -raw redis_url)"
V2_IMAGE='<acr>.azurecr.us/drone-audio-archiver@sha256:<digest>'
[[ "$V2_IMAGE" =~ @sha256:[0-9a-f]{64}$ ]]

# Resolve mutable live tags to immutable digests. These are the only rollback
# images allowed before a v2 commit; never capture a tag as the rollback pin.
pin_image_by_digest() {
  local image="$1" digest
  if [[ "$image" == *@sha256:* ]]; then
    printf '%s\n' "$image"
    return
  fi
  digest="$(az acr manifest show-metadata "$image" --only-show-errors \
    --query digest -o tsv)"
  test -n "$digest"
  printf '%s@%s\n' "${image%:*}" "$digest"
}
PRIMARY_OLD_IMAGE="$(pin_image_by_digest "$(az containerapp show \
  -g "$RG" -n "$PRIMARY" \
  --query 'properties.template.containers[0].image' -o tsv)")"
OWA_OLD_IMAGE="$(pin_image_by_digest "$(az containerapp show \
  -g "$RG" -n "$OWA" \
  --query 'properties.template.containers[0].image' -o tsv)")"

# min-replicas=0 can leave an active/live revision during the Container Apps
# cooldown. The format boundary requires explicit revision deactivation.
deactivate_active_revisions() {
  local app="$1" revision
  while IFS= read -r revision; do
    [[ -z "$revision" ]] || az containerapp revision deactivate \
      -g "$RG" -n "$app" --revision "$revision"
  done < <(az containerapp revision list -g "$RG" -n "$app" --all \
    --query '[?properties.active==`true`].name' -o tsv)
}

# Baseline the durable queues. Nonzero is allowed, but counts must remain
# explainable; never manually XACK a bodyless PEL id without Blob outbox proof.
for stream in audio_bursts audio_segments audio_bursts_hold audio_bursts_owa; do
  redis-cli -u "$ARCHIVER_REDIS_URL" XPENDING "$stream" archiver
done
for prefix in outbox outbox-quad; do
  az storage blob list --account-name "$STORAGE_ACCOUNT" --container-name audio \
    --auth-mode key --prefix "$prefix/" --num-results '*' \
    --query 'length(@)' -o tsv
done
```

Before continuing, confirm the applied storage policy has no delete action for
either exact outbox prefix, Blob/Redis are healthy, and neither app logs an
outbox retry, deferred close, or hourly-commit failure.

The effective OWA cap is currently 10,000 entries, about 24 minutes at the rate
measured during the 2026-08-09 rollout. `XPENDING` cannot see never-delivered
entries trimmed while the apps are stopped. Prefer pausing producers when their
upstream buffer is known durable; otherwise this runbook imposes a hard
five-minute stop window (about 4.8× headroom at that rate) and checks the actual
retained stream boundary. Run from an environment with
`archiver/requirements.txt` installed.

Stop and drain **both old apps before staging either new image**:

```bash
CUTOVER_DEADLINE_EPOCH=$(( $(date +%s) + 300 ))
CUTOVER_STATE="$(mktemp)"
cutover_guard() {
  python ../../archiver/scripts/check_cutover_streams.py \
    --redis-url "$ARCHIVER_REDIS_URL" \
    --deadline-epoch "$CUTOVER_DEADLINE_EPOCH" \
    --state-file "$CUTOVER_STATE"
}
cutover_guard

for app in "$PRIMARY" "$OWA"; do
  az containerapp update -g "$RG" -n "$app" \
    --min-replicas 0 --max-replicas 1
  deactivate_active_revisions "$app"
done

# Repeat until both commands print no rows. Do not proceed merely because the
# latest revision says min=0; every old revision must be inactive with zero
# live replicas.
for app in "$PRIMARY" "$OWA"; do
  az containerapp revision list -g "$RG" -n "$app" --all \
    --query '[?properties.active==`true` || properties.replicas > `0`].[name,properties.active,properties.replicas,properties.template.containers[0].image]' \
    -o table
done
cutover_guard
```

Recheck PEL/outbox counts and shutdown logs. If drain failed, keep both apps at
zero, restore the dependency, and restart the captured old images only if no v2
manifest has committed. Once every old replica is confirmed gone, stage v2 at
zero replicas and verify the exact digest:

```bash
for app in "$PRIMARY" "$OWA"; do
  main_bypass=false
  source_stream=audio_bursts
  outbox_prefix=outbox-quad
  if [[ "$app" == "$OWA" ]]; then
    main_bypass=true
    source_stream=audio_bursts_owa
    outbox_prefix=outbox
  fi
  az containerapp update -g "$RG" -n "$app" --image "$V2_IMAGE" \
    --set-env-vars "ARCHIVER_MAIN_BYPASS_VOICE=$main_bypass" \
      "ARCHIVER_OUTBOX_ENABLED=true" \
      "ARCHIVER_OUTBOX_PREFIX=$outbox_prefix" \
      "ARCHIVER_REDIS_STREAM=$source_stream" \
    --min-replicas 0 --max-replicas 1
  az containerapp show -g "$RG" -n "$app" \
    --query '{revision:properties.latestRevisionName,image:properties.template.containers[0].image,min:properties.template.scale.minReplicas}' \
    -o table
  az containerapp show -g "$RG" -n "$app" \
    --query "properties.template.containers[0].env[?name=='ARCHIVER_MAIN_BYPASS_VOICE' || name=='ARCHIVER_OUTBOX_ENABLED' || name=='ARCHIVER_OUTBOX_PREFIX' || name=='ARCHIVER_REDIS_STREAM'].{name:name,value:value}" \
    -o table
  # Container Apps can launch the staging revision despite min=0. Deactivate
  # it explicitly, then prove that no revision is active or live.
  deactivate_active_revisions "$app"
  az containerapp revision list -g "$RG" -n "$app" --all \
    --query '[?properties.active==`true` || properties.replicas > `0`].[name,properties.active,properties.replicas,properties.template.containers[0].image]' \
    -o table
  cutover_guard
done
```

Every staged image must be the v2 digest, every replica count must be zero, and
the earlier all-revision query must still show no live old replica. Start and
verify the apps one at a time:

```bash
for app in "$PRIMARY" "$OWA"; do
  az containerapp update -g "$RG" -n "$app" \
    --min-replicas 1 --max-replicas 1
  az containerapp revision list -g "$RG" -n "$app" --all \
    --query '[?properties.replicas > `0`].[name,properties.replicas,properties.template.containers[0].image]' \
    -o table
  az containerapp logs show -g "$RG" -n "$app" --tail 200
  cutover_guard
done
```

The acceptance gate is all of the following:

- exactly one live replica per app and every live replica uses the v2 digest;
- both apps explicitly have `ARCHIVER_OUTBOX_ENABLED=true`; primary uses
  `audio_bursts` + `outbox-quad` with main bypass `false`, while OWA uses
  `audio_bursts_owa` + `outbox` with main bypass `true`;
- startup recovery/reclaim completes without unresolved outbox-write failures;
- a newly committed stable manifest has `_archive_commit.schema_version == 2`,
  its `audio_blob` exists, and its downloaded SHA-256 equals
  `_archive_commit.audio_sha256`;
- the stable `audio_catalog` hour row has the same `archive_transaction_id` and
  points at `audio/<audio_blob>`; and
- the canary burst's outbox object disappears only after that manifest commit.

After this gate, Terraform may reconcile both app resources; overlapping v2
revisions are protected by the lease/CAS protocol. If a fault occurs **before**
any v2 manifest commits, scale to zero and the captured old images may be
restored with the same stopped-stage sequence:

```bash
for app in "$PRIMARY" "$OWA"; do
  az containerapp update -g "$RG" -n "$app" \
    --min-replicas 0 --max-replicas 1
  deactivate_active_revisions "$app"
done
for app in "$PRIMARY" "$OWA"; do
  az containerapp revision list -g "$RG" -n "$app" --all \
    --query '[?properties.active==`true` || properties.replicas > `0`].[name,properties.active,properties.replicas,properties.template.containers[0].image]' \
    -o table
done
# GATE: both queries above must print no rows before either old image is staged.
az containerapp update -g "$RG" -n "$PRIMARY" --image "$PRIMARY_OLD_IMAGE" \
  --min-replicas 0 --max-replicas 1
az containerapp update -g "$RG" -n "$OWA" --image "$OWA_OLD_IMAGE" \
  --min-replicas 0 --max-replicas 1
for app in "$PRIMARY" "$OWA"; do
  deactivate_active_revisions "$app"
done
# Verify the digest-pinned old images are staged with no active/live revision,
# then set min-replicas=1 one app at a time.
```

After the first schema-v2 commit, never restart either old image: scale both
apps to zero and roll forward with a fixed v2-compatible image.

## Local end-to-end (no Azure account)

Uses Azurite (Storage emulator) + Redis in docker. Short window so buckets flush
in seconds instead of an hour.

```bash
cd archiver
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
docker compose up -d                      # redis + azurite

AZURITE='DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;BlobEndpoint=http://127.0.0.1:10000/devstoreaccount1;'

# run the simulator (separate checkout) against the same redis, then:
PYTHONPATH=src python -m archiver.main \
    --redis-url redis://localhost:6379/0 \
    --connection-string "$AZURITE" --container audio --window-seconds 8

# prove the layout:
PYTHONPATH=src python scripts/verify_blobs.py --connection-string "$AZURITE" --container audio
```

## Against Azure

Deploy `infra/terraform` (storage account + lifecycle), then:

```bash
export ARCHIVER_BLOB_ACCOUNT_URL="https://<acct>.blob.core.usgovcloudapi.net/"
export ARCHIVER_BLOB_CONTAINER=audio
PYTHONPATH=src python -m archiver.main --redis-url "$SIM_REDIS_URL"
```

Auth uses `DefaultAzureCredential` (managed identity) when an account URL is set,
or a connection string if provided. Default window is **3600s (1 hour)**.

## Layout
```
src/archiver/
  config.py      env/CLI config (ARCHIVER_*)
  consumer.py    redis stream consumer group -> Burst
  batcher.py     per-device hour bucketing + flush timing
  packager.py    concat an hour of bursts -> one FLAC + manifest
  blobstore.py   Azure Blob writer (sim/prod prefix, upload tier)
  main.py        loop: read -> batch -> flush(package+upload+ack)
scripts/verify_blobs.py   list blobs to prove prefix/tier layout
```
