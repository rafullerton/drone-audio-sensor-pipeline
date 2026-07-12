# Infra — data plane + audio archive (Terraform)

Deploys into an **existing** resource group (RG-scoped access to
`BattleLabAFTAC`). One state, one environment:

- **Runtime data plane** — Azure Cache for Redis (the `audio_bursts` stream,
  TLS-only, no persistence), an Azure Container Apps environment, and the
  **ingest** service (public HTTPS, scales on HTTP concurrency, reaches Redis
  over the URL secret), plus ACR + a managed identity for passwordless pulls.
- **Audio archive** — storage account + container + the two lifecycle policies
  (the retention cost model).

## What it creates
- `azurerm_redis_cache` — Standard C1, TLS 1.2 only, `allkeys-lru`, no AOF/RDB.
- `azurerm_container_app_environment` + `azurerm_container_app` (`ingest`) —
  external HTTPS ingress on 8080, `/healthz` + `/readyz` probes, KEDA HTTP scale.
- `azurerm_container_registry` + `azurerm_user_assigned_identity` (+ AcrPull).
- `azurerm_log_analytics_workspace` — backs the Container Apps environment.
- `azurerm_storage_account` / `_container` — Standard v2, LRS, TLS1.2, private.
- `azurerm_storage_management_policy` — two rules:
  - **`sim/`** → tier to **Cold** immediately, **delete at ~48h** (cost proof).
  - **`prod/`** → **Hot → Cool (1d) → Archive (30d)**, optional delete.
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

> **Drift policy (Option A, 2026-07-02):** every container app sets
> `lifecycle.ignore_changes` on **image and env** — both are managed out-of-band
> with `az containerapp update`; Terraform owns structure (ingress, scale,
> secret wiring, identity). Keep variable defaults equal to production truth —
> they seed any recreate. A full plan without apply-time vars shows false
> destroys on count-gated apps (notably `quarantine_watch_enabled`, default
> false while the app runs) — prefer targeted applies.

## Deploy

```bash
cd infra/terraform
export ARM_ENVIRONMENT=usgovernment
export ARM_SUBSCRIPTION_ID=90801063-ff19-42e4-ac07-e840b1368264   # MCHMR
cp terraform.tfvars.example terraform.tfvars   # set a unique storage_account_name
terraform init
terraform plan      # review
terraform apply
```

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
terraform apply -var="ingest_image=$ACR/ingest:v1"   # roll the ingest revision

terraform output ingest_url                          # https://<fqdn>/v1/bursts
```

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

## Out-of-band env

Env is deliberately out-of-band on every app (Option A above). The
security-relevant values and their TF-default mirrors (`dataplane_variables.tf`):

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
