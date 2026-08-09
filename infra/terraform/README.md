# Infra — data plane + audio archive (Terraform)

Deploys into an **existing** resource group (RG-scoped access to
`BattleLabAFTAC`). One state, one environment:

- **Runtime data plane** — Azure Cache for Redis (the `audio_bursts` stream,
  TLS-only, no persistence), an Azure Container Apps environment, and the
  **ingest** service (public HTTPS, scales on HTTP concurrency, reaches Redis
  over the URL secret), plus ACR + a managed identity for passwordless pulls.
- **Audio archive** — storage account + container + prefix-scoped lifecycle policies
  (the retention cost model).

## What it creates
- `azurerm_redis_cache` — Standard C1, TLS 1.2 only, `allkeys-lru`, no AOF/RDB.
- `azurerm_container_app_environment` + `azurerm_container_app` (`ingest`) —
  external HTTPS ingress on 8080, `/healthz` + `/readyz` probes, KEDA HTTP scale.
- Primary and OWA `azurerm_container_app` archivers — independent Redis rings,
  explicitly enabled durable outboxes, and separately enforced prefixes.
- Optional **Blob Finalizer** plane (repository default: fully disabled):
  existing landing accounts/containers are data-only references and source
  lifecycle adoption is explicit; an explicit auth mode selects managed
  identity or account-key Blob/Queue access, while a dedicated identity owns
  Cosmos access. The plane includes a no-TTL Cosmos source ledger, private
  `raw-recovery`, `quarantine`, and `raw-delete-hold` containers, and a queue in
  an otherwise queue-only storage account. Recovery and quarantine have no
  age-delete lifecycle; only the dedicated delete-hold container's base blobs,
  prior versions, and snapshots expire after their respective lifecycle age
  exceeds a configured threshold of at least seven days.
- `azurerm_container_registry` + `azurerm_user_assigned_identity` (+ AcrPull).
- `azurerm_log_analytics_workspace` — backs the Container Apps environment.
- `azurerm_storage_account` / `_container` — Standard v2, LRS, TLS1.2, private.
- `azurerm_storage_management_policy` — prefix-scoped rules:
  - **`sim/`** → tier to **Cold** immediately, **delete at ~48h** (cost proof).
  - **`prod/`** → **Hot → Cool (1d) → Archive after 60d since last read**, optional delete.
  - **`outbox/` + `outbox-quad/`** → **Cool (1d), never lifecycle-delete**; only the archiver
    removes a staged burst after its corresponding hourly archive commits.
- `gov_receiver.tf` — `drone-audio-gov-receiver`, the **permanent** gov
  blob→Redis ingress, plus optional import-gated management of the existing
  `drone-audio-gov-worker`. Terraform owns both apps' image and consumption
  gates; the landing account/container remain out-of-band and must be preserved.
- `specter.tf` — the parallel 16 kHz branch (`detector-16k` +
  `validator-specter`), gated `enable_specter` (default **true** so applies
  don't tear it down).
- `iothub.tf` — **decommissioned 2026-06-20**: tombstoned to
  `iothub.tf.decommissioned`, both hubs deleted, `azurerm_iothub.main` removed
  from state. There is no IoT Hub / DPS / twin / C2D.

> **Drift policy (Option A, 2026-07-02; archiver exception 2026-08-08):** most
> container apps ignore **image and env** because both are operated out-of-band.
> Both archiver apps now ignore **image only**: their full non-image environments
> are declared, so a plan detects/reconciles attempts to disable
> `ARCHIVER_OUTBOX_ENABLED=true`, select the wrong Redis stream/outbox prefix,
> or remove OWA's explicit main-stream voice bypass.
> The gov receiver/worker migration controls and new Blob Finalizer are stricter:
> Terraform owns their images and environments. A live-source cutover therefore
> rolls the reviewed receiver digest and pauses both legacy consumers from the
> saved plan instead of relying on out-of-band drift.
> A full
> plan without apply-time vars shows false
> destroys on count-gated apps (notably `quarantine_watch_enabled`, default
> false while the app runs) — prefer targeted applies.

## Existing MCHMR state: import and plan

Do **not** copy the greenfield example or invent a new storage account name for
the existing environment. Obtain the authoritative private MCHMR var file; it
must resolve `storage_account_name` to the live `droneaudioarchmchmr` account.
The storage account and container now have `prevent_destroy`, but every plan
must still show no archive replacement or destruction.

The live OWA archiver predates `archiver_owa.tf`; it was imported into the MCHMR
state on 2026-08-09. Keep the idempotent import guard below for a restored or
new state. This fail-closed sequence pins both Azure CLI and Terraform to
Government/MCHMR; auth, cloud, network, or lookup errors stop the script rather
than being misread as “the app is absent.”

```bash
set -euo pipefail
cd infra/terraform
export ARM_ENVIRONMENT=usgovernment
export ARM_SUBSCRIPTION_ID=90801063-ff19-42e4-ac07-e840b1368264
PROD_TFVARS='<secure path to the authoritative MCHMR tfvars>'
test -r "$PROD_TFVARS"

az cloud set --name AzureUSGovernment
az account set --subscription "$ARM_SUBSCRIPTION_ID"
test "$(az account show --query id -o tsv)" = "$ARM_SUBSCRIPTION_ID"

terraform init
configured_storage="$(terraform console -var-file="$PROD_TFVARS" \
  <<< 'var.storage_account_name' | tr -d '"')"
test "$configured_storage" = 'droneaudioarchmchmr'

state_resources="$(terraform state list)"
if ! grep -qx 'azurerm_container_app.archiver_owa' <<< "$state_resources"; then
  owa_id="$(az containerapp show -g BattleLabAFTAC \
    -n drone-audio-archiver-owa --query id -o tsv)"
  test -n "$owa_id"
  terraform import -var-file="$PROD_TFVARS" \
    azurerm_container_app.archiver_owa "$owa_id"
fi

terraform plan -var-file="$PROD_TFVARS" -out=mchmr-reviewed.tfplan
terraform show -no-color mchmr-reviewed.tfplan
```

Stop if the plan replaces/destroys the storage account/container, creates the
OWA app, or changes an unexpected app. Before any app-inclusive apply or image
rollout, follow the
[schema-v2 first production rollout](../../archiver/README.md#schema-v2-first-production-rollout).
Even an environment-only archiver change creates a revision and can overlap the
unsafe pre-v2 writer. On 2026-08-09 the OWA import, targeted Cool-only outbox
lifecycle apply, and stopped schema-v2 rollout were completed. The full plan
also exposed unrelated application/count-variable drift and was deliberately
not applied; continue to review and apply only the intended saved plan.

## Blob Finalizer infrastructure (inert repository defaults)

The Blob/drop redesign is represented by `blob_sources.tf` and
`blob_finalizer.tf`. Its repository defaults are intentionally inert; inspect
the target environment rather than treating these values as deployment status:

```hcl
blob_finalizer_infrastructure_enabled = false
blob_finalizer_mode                   = "disabled"
blob_finalizer_storage_auth_mode      = "managed_identity"
blob_finalizer_source_allowlist       = []
blob_finalizer_managed_source_policy_aliases = []
blob_finalizer_external_source_deleters_disabled = false
blob_finalizer_reconcile_enabled      = true
blob_finalizer_eventgrid_enabled      = false
blob_finalizer_changefeed_enabled     = false
blob_finalizer_changefeed_source_alias = ""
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

`blob_finalizer_sources` names existing landing accounts and containers. They
are `data` references, so Terraform never owns or destroys those raw accounts
or containers. Enabling infrastructure creates a separate recovery account
with private `raw-recovery`, `quarantine`, and `raw-delete-hold` containers, a
queue-only account, the existing protected archive-account `audio-shadow`
container, a Cosmos ledger partitioned by `/source_key`, a dedicated Cosmos
identity, and a Container App sized by default at 2 vCPU / 4 GiB with a
120-second termination grace period. `FINALIZER_RAW_DELETE_ENABLED` is
hard-coded `false`; there is no age-delete action on pending, quarantined,
recovery, or shadow data. A separate recovery-account management policy matches
only `raw-delete-hold/` and removes base blobs, prior versions, and snapshots
after their respective lifecycle age exceeds
`blob_finalizer_delete_hold_after_days`, whose validated minimum is seven days.
It never matches `raw-recovery` or `quarantine`.

`blob_finalizer_delete_source_allowlist` accepts an exact immutable source
ledger `source_key`, not a Blob name. Enable cleanup for one key as the canary;
the literal `["*"]` backlog selection is valid only after that canary's restore,
deletion-receipt, and queue-ACK evidence passes review.

`blob_finalizer_storage_auth_mode` is explicit. The backward-compatible
`managed_identity` value creates the mode-specific Blob/Queue/AcrPull role
assignments. The current limited-privilege deployment sets `account_key`:
Terraform creates none of those ARM role assignments, uses ACR admin credentials,
and injects the allowlisted source, queue, recovery, and publication connection
strings only through Container App secrets. `raw-delete-hold` reuses that same
recovery connection-string secret; it adds no credential or role assignment.
Cosmos continues to use the dedicated managed identity and Cosmos SQL role
assignments. Terraform state and saved plans contain secret values even though
normal CLI rendering redacts them; keep state access-controlled and encrypted,
create saved plans only in a mode-`0700` temporary directory with files mode
`0600`, and never commit them.

An ETag is a fence, not a backup: if an unversioned source is overwritten or
deleted before download, the queued generation is unrecoverable. Every active
source must therefore declare `generation_protection="versioning"` (Blob
versioning enabled and no version-deletion policy) or
`generation_protection="write_once"` (reviewed unique-name producer contract
plus RBAC/process controls preventing overwrite and deletion). The default
`unverified` fails active plans. The current live source accounts have not yet
proven either contract, so that evidence is a deployment prerequisite.

The enabled-by-default reconciliation scanner lists every allowlisted source in
bounded pages and emits a full immutable `QueueJob`. Cosmos dispatch claims
suppress repeated scans across replicas and release failed sends for retry.
Sources attested as `generation_protection="versioning"` are listed with Blob
versions and deleted generations included, so overwrite protection is actually
consumed rather than leaving prior versions stranded behind the current name.
`blob_finalizer_eventgrid_enabled=false` is the safe default while Event Grid is
unregistered in Gov; when enabled later, its standard `EventGridSchema`
envelope is only an optional duplicate trigger. Both paths resolve through
trusted `FINALIZER_SOURCE_CONFIG_JSON` and can never supply arbitrary account
URLs or aliases.

Where Event Grid cannot be registered, the singular account-key Change Feed
dispatcher is the live trigger. It checkpoints its cursor only after a complete
page has reached the dedicated `blob-finalizer-live-jobs` queue. Workers always
poll that queue before the historical reconciliation queue, so a retained-source
backlog cannot age fresh detections out of the live window. Replayed or duplicate
events remain safe because every job carries the immutable ETag/version identity.
For sources that attest upload time follows capture time,
`blob_finalizer_live_demotion_enabled=true` moves an expired priority job to the
archival queue with destination-send-before-source-ACK ordering. Send or ACK
failure can create a safe duplicate but cannot lose the immutable job.

Do not apply this plane until the redesign's tests, shadow parity, cost evidence,
and rollback plan have been reviewed and the user explicitly authorizes a
deployment. The intended staged configuration is:

1. `blob_finalizer_infrastructure_enabled=true`,
   `blob_finalizer_mode="disabled"`, stream archiver skip false;
2. import/adopt each source account's singleton lifecycle policy through
   `blob_finalizer_managed_source_policy_aliases`, review the plan that removes
   every age-delete rule, and separately disable any external cleanup/deletion
   path;
3. configure a Terraform-owned immutable `blob_finalizer_image`
   (`@sha256:...`) and shadow only an isolated copy under an alias explicitly
   marked `shadow_copy=true`. The live `govinboundmchmr/inbound` source is
   rejected in shadow. In `account_key` mode set
   `blob_finalizer_shadow_account_source_alias` to that allowlisted alias; an
   additive `audio-shadow` container is created in the isolated source account,
   and the production archive key is not injected into the shadow revision.
   Keep landing deletion, recovery tiering, and archiver skip false; shadow
   writes only to that isolated `audio-shadow`, reads `audio_catalog` to
   preserve the authoritative historical partition family, and has no
   production catalog/SOH or canonical-write role. Configure an explicit
   `blob_finalizer_archive_hole_window_seconds` and an independent
   `blob_finalizer_archive_non_owa_hole_window_seconds`; for the reviewed
   AWS/OWA migration use hourly before `2026-08-07T10:00:00Z` and 15-minute
   after via the cutover variables shown in `terraform.tfvars.example`, while
   quad/hold holes remain hourly;
4. before an active live-gov cutover, adopt/import
   `drone-audio-gov-worker`, then use Terraform to roll both gov apps to the
   same approved immutable gate-compatible `gov_receiver_image`. In a separate
   saved plan set `gov_blob_consumption_paused=true`; this turns off dispatcher
   poll/dispatch, removes the worker scaler, and forces its replica floor to
   zero. Verify old revisions and queue leases have drained;
5. configure `blob_finalizer_redis_headroom_rules` for every current Quad, OWA,
   hold, voice, candidate, validator, OWA archive/Navi, and detection-sink consumer
   group (the reviewed topology is shown in `terraform.tfvars.example`). Keep
   outbox-enabled archiver intake active while canonical flushes run; do not
   compensate for a blocking flush by weakening its Redis headroom gate.
   `archiver_redis_batch_count` must remain strictly below every archiver
   `max_pending` ceiling (the production default is 64 below 100). Then
   only after approval set `blob_finalizer_mode="active"` and
   `blob_finalizer_cutover_approved=true`; and
6. finally enable archiver skip for a non-empty subset of the finalizer
   allowlist. Unknown/missing modes continue through stream archival.

After the stateful plane is created/imported, pause it with
`blob_finalizer_mode="disabled"`; do not flip
`blob_finalizer_infrastructure_enabled` back to false. `prevent_destroy` will
block that from removing the recovery account, containers, recovery-account
lifecycle policy, queue, ledger, or identity.

Terraform preconditions reject an enabled mode without a trigger, immutable
image, managed retention-only policy for every allowlisted source, required
external-deleter attestation, or a valid source allowlist. Shadow rejects the
known live gov source and any alias not marked `shadow_copy=true`. Active
mode rejects any source without a reviewed generation-protection contract.
Active live-gov mode additionally rejects an unmanaged/unpaused legacy worker
or a gov image that is not both immutable and explicitly approved. Active mode
also requires cutover approval and the complete Redis consumer headroom topology.
Landing deletion/tiering and archiver skip have separate fail-closed gates. At
runtime, missing groups and Redis probe failures fail closed; raw recovery
deletion is not exposed as a variable.

Storage lifecycle policy is account-wide and singleton. Enabling a source alias
therefore adopts the entire policy for that account; it is not an additive rule.
The declared replacement has one Cool-only rule per configured landing
container and deliberately has no Archive/delete action. If a source account
already has a management policy, import it before the first plan. A missing
import would make Terraform propose a conflicting create and is a hard stop:

```bash
FINALIZER_TFVARS='<reviewed bootstrap tfvars>'
test -r "$FINALIZER_TFVARS"
SOURCE_ACCOUNT_ID='/subscriptions/<sub>/resourceGroups/<source-rg>/providers/Microsoft.Storage/storageAccounts/<source-account>'
SOURCE_POLICY_ID="$SOURCE_ACCOUNT_ID/managementPolicies/default"
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_storage_management_policy.blob_finalizer_source["<source-account>"]' \
  "$SOURCE_POLICY_ID"
```

For an account confirmed to have no policy, a reviewed plan may create the
retention-only policy. Do not enter shadow mode until that policy change has
completed and every non-lifecycle deleter for the source has been disabled.

The existing gov worker is import-gated. Adopt it while the finalizer remains
disabled and legacy consumption remains on; never let Terraform propose a
second app with the same name:

```bash
FINALIZER_TFVARS='<reviewed bootstrap tfvars>'
GOV_WORKER_ID='/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.App/containerApps/drone-audio-gov-worker'

# The bootstrap file sets:
#   blob_finalizer_mode          = "disabled"
#   gov_worker_management_enabled = true
#   gov_blob_consumption_paused  = false
#   gov_source_delete_enabled    = false
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_container_app.gov_worker[0]' "$GOV_WORKER_ID"
terraform plan -var-file="$FINALIZER_TFVARS" -out=gov-worker-adoption.tfplan
terraform show -no-color gov-worker-adoption.tfplan
```

The adoption plan may reconcile explicitly reviewed in-place fields, but must
not create, replace, or destroy the worker. `prevent_destroy` intentionally
makes a later attempt to turn `gov_worker_management_enabled` back off fail.
After adoption, Terraform owns the worker image, environment, replicas, and
scaler; secrets remain rotation-managed.

If any finalizer-owned resource already exists out-of-band, import every
stateful object before the first plan. Use a bootstrap var file with
`blob_finalizer_infrastructure_enabled=true` and
`blob_finalizer_mode="disabled"`; keep both allowlists empty and archiver skip
false. The resource IDs follow these Azure Resource Manager forms (substitute
the reviewed subscription, resource group, account, and object names):

```bash
set -euo pipefail
cd infra/terraform
FINALIZER_TFVARS='<reviewed bootstrap tfvars>'
test -r "$FINALIZER_TFVARS"

RECOVERY_ACCOUNT_ID='/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<recovery-account>'
QUEUE_ACCOUNT_ID='/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<queue-account>'
COSMOS_CONTAINER_ID='/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.DocumentDB/databaseAccounts/<cosmos>/sqlDatabases/drone/containers/<ledger-container>'

terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_storage_account.blob_finalizer_recovery[0]' "$RECOVERY_ACCOUNT_ID"
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_storage_container.blob_finalizer_recovery[0]' \
  "$RECOVERY_ACCOUNT_ID/blobServices/default/containers/raw-recovery"
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_storage_container.blob_finalizer_quarantine[0]' \
  "$RECOVERY_ACCOUNT_ID/blobServices/default/containers/quarantine"
# If raw-delete-hold or the recovery-account singleton management policy was
# created out of band, import it too. Otherwise the reviewed bootstrap plan
# creates both resources.
# terraform import -var-file="$FINALIZER_TFVARS" \
#   'azurerm_storage_container.blob_finalizer_delete_hold[0]' \
#   "$RECOVERY_ACCOUNT_ID/blobServices/default/containers/raw-delete-hold"
# terraform import -var-file="$FINALIZER_TFVARS" \
#   'azurerm_storage_management_policy.blob_finalizer_recovery[0]' \
#   "$RECOVERY_ACCOUNT_ID/managementPolicies/default"
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_storage_container.blob_finalizer_shadow[0]' \
  '/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<archive-account>/blobServices/default/containers/audio-shadow'
# account_key shadow adds a second protected container without moving the
# already-managed archive-account container above:
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_storage_container.blob_finalizer_account_key_shadow[0]' \
  '/subscriptions/<sub>/resourceGroups/<source-rg>/providers/Microsoft.Storage/storageAccounts/<isolated-shadow-account>/blobServices/default/containers/audio-shadow'
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_storage_account.blob_finalizer_queue[0]' "$QUEUE_ACCOUNT_ID"
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_storage_queue.blob_finalizer_jobs[0]' \
  "$QUEUE_ACCOUNT_ID/queueServices/default/queues/blob-finalizer-jobs"
terraform import -var-file="$FINALIZER_TFVARS" \
  'azurerm_cosmosdb_sql_container.blob_source_ledger[0]' "$COSMOS_CONTAINER_ID"
```

Import the identity and Container App too if operators created them manually;
do not let a plan propose duplicates. `managed_identity` Blob/Queue/ACR mode
requires a User Access Administrator (or equivalent) to create/import its ARM
role assignments. `account_key` mode is the approved fallback for an RG
Contributor that can list account keys but cannot write role assignments: its
plan must create zero `azurerm_role_assignment.blob_finalizer_*` instances and
must retain the Cosmos identity/SQL roles. Never put literal credentials in a
var file. After imports, save and inspect a full plan. It must show only the
explicitly adopted retention-only source policies, no stateful destroy or
replacement, and exactly one raw age-delete rule scoped to
`raw-delete-hold/` block Blobs, covering base blobs, prior versions, and
snapshots only after a threshold of at least seven days. The plan must leave
`raw-recovery` and `quarantine` outside every delete filter, set
`FINALIZER_MODE=disabled`, and keep
`ARCHIVER_BLOB_SOURCE_SKIP_ENABLED=false` on both archivers.

Event Grid is not required. Keep `blob_finalizer_eventgrid_enabled=false` in the
current subscription and use the account-key Change Feed dispatcher for live
priority plus bounded reconciliation for historical gap repair. Only
if a later reviewed plan enables the optional duplicate trigger, verify provider
registration first; a non-`Registered` result then blocks that optional plan and
is not authorization to register it:

```bash
az provider show --namespace Microsoft.EventGrid \
  --query registrationState -o tsv
```

## Greenfield only

Use this path only when there is no existing Terraform state, archive account,
or OWA app. It is not a recovery path for MCHMR:

```bash
set -euo pipefail
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars
# Set a genuinely new, globally unique storage_account_name and other inputs.
terraform init
terraform plan -out=greenfield.tfplan
terraform show -no-color greenfield.tfplan
terraform apply greenfield.tfplan
```

The first apply bootstraps ACR and uses the non-consuming placeholder image for
both archiver resources. **Do not enable any producer yet.** Build one immutable
schema-v2 archiver image, stage it on both apps with the correct main-stream
bypass, and verify both consumers before deploying ingest or pointing a phone or
feed at it:

```bash
ACR="$(terraform output -raw acr_login_server)"
RG="$(terraform output -raw resource_group_name)"
az acr build -r "${ACR%%.*}" -t drone-audio-archiver:v2 ../../archiver
V2_IMAGE="$ACR/drone-audio-archiver@sha256:<digest-from-build>"

az containerapp update -g "$RG" \
  -n drone-audio-archiver --image "$V2_IMAGE" \
  --set-env-vars ARCHIVER_MAIN_BYPASS_VOICE=false
az containerapp update -g "$RG" \
  -n drone-audio-archiver-owa --image "$V2_IMAGE" \
  --set-env-vars ARCHIVER_MAIN_BYPASS_VOICE=true

# GATE: both apps must show the immutable v2 digest, one healthy replica, the
# expected stream/outbox/bypass env, and successful startup recovery/reclaim.
az containerapp show -g "$RG" \
  -n drone-audio-archiver \
  --query 'properties.template.containers[0].{image:image,env:env}' -o json
az containerapp show -g "$RG" \
  -n drone-audio-archiver-owa \
  --query 'properties.template.containers[0].{image:image,env:env}' -o json
for app in drone-audio-archiver drone-audio-archiver-owa; do
  az containerapp revision list -g "$RG" -n "$app" --all \
    --query '[?properties.replicas > `0`].[name,properties.replicas,properties.template.containers[0].image]' \
    -o table
  az containerapp replica count -g "$RG" -n "$app"
  az containerapp logs show -g "$RG" -n "$app" --tail 200
done
```

Replace the digest placeholder with the pushed manifest digest; never deploy a
mutable tag as the gate. Each revision query must show exactly one live replica
at that digest, each count must be `1`, and logs must show successful startup
recovery/reclaim with no outbox or hourly-commit error. Only after both
archivers pass may the ingest rollout below begin accepting producer traffic.

> Requires write rights in the target RG. With RG-scoped Contributor this works;
> with read-only access `apply` will fail (same wall the IoT Hub once hit). If you
> lack role-assignment rights, set `grant_acr_pull = false` and use ACR admin
> credentials for the image pull.

## Deploy the ingest service (two-phase)

The first `apply` stands up Redis + the Container Apps environment with a public
placeholder image. Then build the real ingest image into ACR and redeploy:

```bash
ACR=$(terraform output -raw acr_login_server)        # <name>.azurecr.us
az acr build -r "${ACR%%.*}" -t ingest:v1 ../../ingest   # build + push from ingest/
INGEST_IMAGE="$ACR/ingest@sha256:<digest-from-build>"
az containerapp update -g "$(terraform output -raw resource_group_name)" \
  -n drone-audio-ingest --image "$INGEST_IMAGE"
az containerapp show -g "$(terraform output -raw resource_group_name)" \
  -n drone-audio-ingest --query 'properties.template.containers[0].image' -o tsv

terraform output ingest_url                          # https://<fqdn>/v1/bursts
```

The image field is operated out-of-band and ignored by Terraform, so a later
`terraform apply -var=ingest_image=...` does not roll an existing app. Verify the
immutable digest and readiness before exposing the URL to any producer.

Point the phone (and any HTTP producer) at that URL; set `ingest_auth_token`.
Phones now authenticate by **signing** each burst (`X-Device-JWS`) after enrolling
an ES256 key, and pull any config (incl. a token, where used) from the signed
`/v1/device-config` endpoint — there is **no IoT Hub twin** to hand tokens through
(decommissioned 2026-06-20; `iothub.tf` is tombstoned as `iothub.tf.decommissioned`
and `azurerm_iothub.main` was removed from state). The resampler/archiver/
detector read the same Redis the ingest writes:

```bash
export RESAMPLER_REDIS_URL="$(terraform output -raw redis_url)"   # rediss://...:6380/0
export ARCHIVER_REDIS_URL="$(terraform output -raw redis_url)"
```

## Point the archiver at it
```bash
export ARCHIVER_BLOB_ACCOUNT_URL="$(terraform output -raw archiver_account_url)"
# (managed identity) — or build a connection string from the account key.
export ARCHIVER_BLOB_CONTAINER="$(terraform output -raw container_name)"
```

## Environment configuration

Most app environments remain deliberately out-of-band (Option A above). The two
archiver environments are the exception: they are fully Terraform-owned so
durability and stream-routing drift is visible and repairable. Security-relevant
values and their TF-default mirrors (`dataplane_variables.tf`):

```bash
INGEST_ENFORCE_SIGNED_PREFIXES=GRANITE-,IRONWOOD-,COOPER-,MESO-,BENCH-
                                          # all phone site codewords must sign; token
                                          # feeders (GOV-*/HNL*, webcam) are exempt
INGEST_KEY_TTL_S=7776000                  # 90-day device keys
ADMIN_DEVICES_SOURCE=registry             # admin Registered tab = signing registry
ARCHIVER_SKIP_ORIGINS=sim,gov-noarchive   # don't archive sim / no-archive gov bursts
```

## Apps deployed out-of-band (NOT in this TF)

Some Container Apps are managed entirely via `az` and have **no resource in this
TF**, so a `terraform plan/apply` won't see or reconcile them — expected, and part
of why this working copy must not be blindly applied:

- **`drone-audio-tracker`** — Bloodhound track-fusion side-tool; built + rolled
  manually (image `drone-audio-tracker`). No `tracker.tf` by design.
- **`drone-audio-detector-8k`** — Kilo 8k comparison detector (currently parked;
  see docs/GLOSSARY.md).

`drone-audio-gov-worker` is no longer permanently out-of-band: its Terraform
resource is default-off only to require an explicit import. Once
`gov_worker_management_enabled=true` is imported, Terraform owns its image,
environment, replica bounds, and scaler and protects it from destroy.

## Observe the cost proof
- Tiers per blob: `az storage blob list --account-name <acct> -c audio --query "[].{n:name,tier:properties.blobTier}" -o table`
- Spend: Portal → Cost Management → filter by the storage account / `sim` vs `prod`.
- After ~2 daily lifecycle passes, `sim/` blobs are gone; `prod/` blobs show Cool/Archive.
