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
- `azurerm_container_registry` + `azurerm_user_assigned_identity` (+ AcrPull).
- `azurerm_log_analytics_workspace` — backs the Container Apps environment.
- `azurerm_storage_account` / `_container` — Standard v2, LRS, TLS1.2, private.
- `azurerm_storage_management_policy` — prefix-scoped rules:
  - **`sim/`** → tier to **Cold** immediately, **delete at ~48h** (cost proof).
  - **`prod/`** → **Hot → Cool (1d) → Archive after 60d since last read**, optional delete.
  - **`outbox/` + `outbox-quad/`** → **Cool (1d), never lifecycle-delete**; only the archiver
    removes a staged burst after its corresponding hourly archive commits.
- `gov_receiver.tf` — `drone-audio-gov-receiver`, the **permanent** gov
  blob→Redis ingress (SAS-written inbound container → 5 s FLAC bursts; poller
  gated `gov_poll_enabled`, default true). Blob backend is out-of-band —
  preserve it.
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
- **`drone-audio-gov-worker`** — KEDA-scaled gov ingest workers (PR #97); shares
  the `drone-audio-gov-receiver` image.
- **`drone-audio-detector-8k`** — Kilo 8k comparison detector (currently parked;
  see docs/GLOSSARY.md).

## Observe the cost proof
- Tiers per blob: `az storage blob list --account-name <acct> -c audio --query "[].{n:name,tier:properties.blobTier}" -o table`
- Spend: Portal → Cost Management → filter by the storage account / `sim` vs `prod`.
- After ~2 daily lifecycle passes, `sim/` blobs are gone; `prod/` blobs show Cool/Archive.
